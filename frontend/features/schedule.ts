import { ApiRequestError, api } from "../core/api";
import {
  notifyDirtyProvidersChanged,
  hasDirtyDrafts,
  registerDirtyProvider
} from "../core/draft";
import { byId, datesBetween, escapeHtml, setInlineError, showMessage } from "../core/dom";
import { confirmDiscardDrafts } from "../core/navigation";
import { confirmAction } from "../core/confirm";
import { shiftDisplay, shiftTitle } from "../core/shift-display";
import { loadPersistedUi, persistUi, writeUrlState } from "../core/state";
import type {
  Assignment,
  Employee,
  GenerationJob,
  Period,
  PeriodDetail,
  ShiftType,
  Version
} from "../core/types";
import { ExcelGrid, type GridCell } from "../grid/excel-grid";
import { resolveShiftPaste } from "../grid/paste-resolver";
import { renderSimultaneousStaffingDetails, type SimultaneousStaffingIssue } from "./diagnostic-staffing";

export function employeesForSavedVersion(
  employees: Employee[],
  assignments: Assignment[],
  period?: Pick<PeriodDetail, "start_date" | "end_date">
): Employee[] {
  const assignedEmployeeIds = new Set(
    assignments.map((assignment) => assignment.employee_id)
  );
  return employees
    .filter(
      (employee) =>
        !period || employeeOverlapsPeriod(employee, period) || assignedEmployeeIds.has(employee.id)
    )
    .sort((a, b) => a.display_order - b.display_order || a.name.localeCompare(b.name));
}

export function savedVersionEmployeeLabel(employee: Employee): string {
  return employee.name;
}

export function employeeOverlapsPeriod(
  employee: Employee,
  period: Pick<PeriodDetail, "start_date" | "end_date">
): boolean {
  if (employee.hired_on && employee.hired_on > period.end_date) return false;
  if (employee.retired_on && employee.retired_on < period.start_date) return false;
  return true;
}

export function employeeAvailableOnDate(employee: Employee, targetDate: string): boolean {
  if (employee.hired_on && targetDate < employee.hired_on) return false;
  if (employee.retired_on && targetDate > employee.retired_on) return false;
  return true;
}

export type ShiftSummaryColumn = {
  id: string;
  symbol: string;
  name: string;
  code: string;
};

export type ShiftSummaryRow = {
  employee: Employee;
  counts: Record<string, number>;
};

export type DailyShiftCountColumn = {
  target_date: string;
  label: string;
  className: string;
};

export type DailyShiftCountRow = {
  symbol: string;
  title: string;
  counts: Record<string, number>;
  names: Record<string, string[]>;
};

type StaffingGroupRelaxationCandidate = {
  rule_id: string;
  target_date: string;
  group_name: string;
  current_min_count: number;
  min_count: number;
  message?: string;
  member_shifts?: string[];
};

type AbsenceRelaxationCandidate = StaffingGroupRelaxationCandidate;

type StaffingGroupRelaxationSelection = {
  rule_id: string;
  target_date: string;
  min_count: number;
};

type StaffingGroupShortfall = {
  rule_id: string;
  group_name: string;
  target_date: string;
  required_count: number;
  actual_count: number;
  shortage_count: number;
  member_shifts?: string[];
};

const shiftSummaryColumns: ShiftSummaryColumn[] = [
  { id: "early", symbol: "早", name: "早", code: "EARLY" },
  { id: "triangle", symbol: "△", name: "△", code: "DAY" },
  { id: "late", symbol: "遅", name: "遅", code: "LATE" },
  { id: "night", symbol: "夜", name: "夜", code: "NIGHT" },
  { id: "postNight", symbol: "明", name: "明", code: "POST_NIGHT" },
  { id: "rest", symbol: "休", name: "休", code: "REST" },
  { id: "paidLeave", symbol: "有休", name: "有休", code: "PAID_LEAVE" },
  { id: "other", symbol: "他", name: "他", code: "OTHER" }
];

const EXTRA_EARLY_SHIFT_CODE = "SHIFT_EXTRA_EARLY";
const EXTRA_EARLY_SHIFT_SYMBOL = "バ早";

function isExtraEarlyShift(shift: ShiftType | undefined): boolean {
  return Boolean(
    shift &&
      (shift.code === EXTRA_EARLY_SHIFT_CODE || shift.symbol === EXTRA_EARLY_SHIFT_SYMBOL)
  );
}

function assignmentDisplaySymbol(
  assignment: Assignment,
  shift: ShiftType | undefined
): string {
  if (assignment.is_extra_early || isExtraEarlyShift(shift)) return EXTRA_EARLY_SHIFT_SYMBOL;
  return shift?.symbol || assignment.symbol || "不明";
}

function emptyShiftSummaryCounts(): Record<string, number> {
  return Object.fromEntries(shiftSummaryColumns.map((column) => [column.id, 0]));
}

function isPartOnlyDayShift(shift: ShiftType | undefined): boolean {
  if (!shift) return false;
  return shift.symbol === "③" || shift.symbol === "④" || shift.name === "③" || shift.name === "④";
}

function shiftTextIncludes(shift: ShiftType, keyword: string): boolean {
  return shift.symbol.includes(keyword) || shift.name.includes(keyword);
}

function addShiftSummaryCount(
  counts: Record<string, number>,
  shift: ShiftType | undefined,
  assignment?: Assignment
): void {
  if (!shift) {
    counts.other += 1;
    return;
  }
  if (shiftTextIncludes(shift, "早/休") || shiftTextIncludes(shift, "休/早")) {
    counts.early += 1;
    counts.rest += shift.holiday_units > 0 ? shift.holiday_units / 2 : 0.5;
    return;
  }
  if (shiftTextIncludes(shift, "早/有")) {
    counts.early += 1;
    counts.paidLeave += shift.paid_leave_units > 0 ? shift.paid_leave_units / 2 : 0.5;
    return;
  }
  if (shift.category === "EARLY") counts.early += 1;
  else if (shift.category === "DAY" && !isPartOnlyDayShift(shift)) counts.triangle += 1;
  else if (shift.category === "LATE") counts.late += 1;
  else if (shift.category === "NIGHT") counts.night += 1;
  else if (shift.category === "POST_NIGHT") counts.postNight += 1;
  else if (shift.category === "REST") counts.rest += 1;
  else if (shift.category === "PAID_LEAVE") counts.paidLeave += 1;
  else counts.other += 1;
  const holidayUnits =
    shift.holiday_units + (assignment?.is_extra_early && !isExtraEarlyShift(shift) ? 2 : 0);
  if (shift.category !== "REST" && holidayUnits > 0) {
    counts.rest += holidayUnits / 2;
  }
  if (shift.category !== "PAID_LEAVE" && shift.paid_leave_units > 0) {
    counts.paidLeave += shift.paid_leave_units / 2;
  }
}

function formatSummaryValue(value: number): string {
  if (!value) return "";
  return Number.isInteger(value) ? String(value) : value.toFixed(1);
}

export function buildShiftSummary(
  employees: Employee[],
  shifts: ShiftType[],
  assignments: Assignment[],
  period?: Pick<PeriodDetail, "start_date" | "end_date">
): { columns: ShiftSummaryColumn[]; rows: ShiftSummaryRow[] } {
  const shiftById = new Map(shifts.map((shift) => [shift.id, shift]));
  const rows = employeesForSavedVersion(employees, assignments, period);
  const rowIds = new Set(rows.map((employee) => employee.id));
  const countsByEmployee = new Map<string, Record<string, number>>();
  for (const assignment of assignments) {
    if (!rowIds.has(assignment.employee_id)) continue;
    const counts = countsByEmployee.get(assignment.employee_id) || emptyShiftSummaryCounts();
    addShiftSummaryCount(counts, shiftById.get(assignment.shift_type_id), assignment);
    countsByEmployee.set(assignment.employee_id, counts);
  }
  return {
    columns: shiftSummaryColumns,
    rows: rows.map((employee) => {
      return { employee, counts: countsByEmployee.get(employee.id) || emptyShiftSummaryCounts() };
    })
  };
}

function assignmentShiftSymbol(
  assignment: Assignment,
  shiftById: Map<string, ShiftType>
): string {
  return assignmentDisplaySymbol(assignment, shiftById.get(assignment.shift_type_id));
}

function assignmentShiftTitle(
  assignment: Assignment,
  shiftById: Map<string, ShiftType>
): string {
  const shift = shiftById.get(assignment.shift_type_id);
  if (assignment.is_extra_early && shift) return `${shift.code} ${shift.name} / バイト早出`;
  return shift ? `${shift.code} ${shift.name}` : assignment.symbol || "不明な勤務";
}

export function renderDailyShiftValue(row: DailyShiftCountRow, date: string): string {
  const names = row.names[date];
  if (names?.length) {
    return names.map((name) => `<span class="block">${escapeHtml(name)}</span>`).join("");
  }
  return row.counts[date] ? `<strong>${row.counts[date]}</strong>` : "";
}

export function buildDailyShiftCounts(
  startDate: string,
  endDate: string,
  shifts: ShiftType[],
  assignments: Assignment[],
  externalNightLeaders: PeriodDetail["external_night_leaders"] = [],
  employees: Employee[] = []
): { columns: DailyShiftCountColumn[]; rows: DailyShiftCountRow[] } {
  const shiftById = new Map(shifts.map((shift) => [shift.id, shift]));
  const columns = datesBetween(startDate, endDate).map((date) => ({
    target_date: date,
    label: dateLabel(date),
    className: dateClass(date)
  }));
  const excludedSymbols = new Set(["ア", "明"]);
  const employeeNames = new Map(employees.map(({ id, name }) => [id, name.trim()]));
  const leaveSymbols = new Set(["休", "有", "有休", "有給", "公休"]);
  const namesBySymbol = new Map<string, Record<string, string[]>>();
  const usedSymbols = new Set<string>();
  const countsBySymbol = new Map<string, Record<string, number>>();
  const increment = (symbol: string, targetDate: string, name?: string): void => {
    if (excludedSymbols.has(symbol)) return;
    const counts =
      countsBySymbol.get(symbol) ||
      Object.fromEntries(columns.map((column) => [column.target_date, 0]));
    counts[targetDate] = (counts[targetDate] || 0) + 1;
    countsBySymbol.set(symbol, counts);
    usedSymbols.add(symbol);
    if (name) {
      const names = namesBySymbol.get(symbol) || {};
      (names[targetDate] ??= []).push(name);
      namesBySymbol.set(symbol, names);
    }
  };
  assignments.forEach((assignment) => {
    const shift = shiftById.get(assignment.shift_type_id);
    if (shift?.category === "POST_NIGHT") return;
    const symbol = assignmentShiftSymbol(assignment, shiftById);
    const leave = shift?.category === "REST" || shift?.category === "PAID_LEAVE" || leaveSymbols.has(symbol);
    increment(symbol, assignment.target_date, leave ? undefined : employeeNames.get(assignment.employee_id) || "氏名不明");
  });
  externalNightLeaders.forEach((leader) => {
    const name = leader.name?.trim();
    if (name) increment("ヤ", leader.target_date, name);
  });
  const rows: Omit<DailyShiftCountRow, "names">[] = [];
  const seenSymbols = new Set<string>();
  const sortedShifts = [...shifts].sort((left, right) => {
    const leftOrder = dailyShiftSymbolOrder(left.symbol, shifts);
    const rightOrder = dailyShiftSymbolOrder(right.symbol, shifts);
    return leftOrder - rightOrder || left.symbol.localeCompare(right.symbol);
  });
  sortedShifts.forEach((shift) => {
    if (
      !usedSymbols.has(shift.symbol) ||
      seenSymbols.has(shift.symbol) ||
      excludedSymbols.has(shift.symbol) ||
      shift.category === "POST_NIGHT"
    ) {
      return;
    }
    seenSymbols.add(shift.symbol);
    rows.push({
      symbol: shift.symbol,
      title: `${shift.code} ${shift.name}`,
      counts:
        countsBySymbol.get(shift.symbol) ||
        Object.fromEntries(columns.map((column) => [column.target_date, 0]))
    });
  });
  assignments.forEach((assignment) => {
    const symbol = assignmentShiftSymbol(assignment, shiftById);
    if (seenSymbols.has(symbol) || excludedSymbols.has(symbol)) return;
    const shift = shiftById.get(assignment.shift_type_id);
    if (shift?.category === "POST_NIGHT") return;
    seenSymbols.add(symbol);
    rows.push({
      symbol,
      title: assignmentShiftTitle(assignment, shiftById),
      counts:
        countsBySymbol.get(symbol) ||
        Object.fromEntries(columns.map((column) => [column.target_date, 0]))
    });
  });
  [...usedSymbols]
    .filter((symbol) => !seenSymbols.has(symbol))
    .sort((left, right) => dailyShiftSymbolOrder(left, shifts) - dailyShiftSymbolOrder(right, shifts))
    .forEach((symbol) => {
      seenSymbols.add(symbol);
      rows.push({
        symbol,
        title: symbol === "ヤ" ? "外部夜勤リーダー" : symbol,
        counts:
          countsBySymbol.get(symbol) ||
          Object.fromEntries(columns.map((column) => [column.target_date, 0]))
      });
    });
  return {
    columns,
    rows: rows.map((row) => ({ ...row, names: namesBySymbol.get(row.symbol) || {} }))
  };
}

function dailyShiftSymbolOrder(symbol: string, shifts: ShiftType[]): number {
  const sorted = [...shifts].sort(
    (left, right) => left.display_order - right.display_order || left.symbol.localeCompare(right.symbol)
  );
  const firstOrder = new Map<string, number>();
  sorted.forEach((shift, index) => {
    if (!firstOrder.has(shift.symbol)) firstOrder.set(shift.symbol, shift.display_order + index / 1000);
  });
  if (symbol !== "⑱") return firstOrder.get(symbol) ?? Number.MAX_SAFE_INTEGER;
  const left = firstOrder.get("4△");
  const right = firstOrder.get("4遅");
  if (left !== undefined && right !== undefined) return (left + right) / 2;
  if (left !== undefined) return left + 0.001;
  if (right !== undefined) return right - 0.001;
  return firstOrder.get(symbol) ?? Number.MAX_SAFE_INTEGER;
}

type ScheduleFeatureOptions = {
  employees: () => Employee[];
  shifts: () => ShiftType[];
  periods: () => Period[];
  onPeriodChanged: (period: PeriodDetail | null) => void;
  onVersionChanged: (version: Version | null) => void;
  onPeriodCreated: (period: Period) => Promise<void>;
  onPeriodDeleted: (periodId: string) => Promise<void>;
};

type GridStatus = {
  selected: number;
  dirty: number;
  errors: number;
  errorMessages: string[];
  canUndo: boolean;
  canRedo: boolean;
};

const GENERATION_JOB_STORAGE_KEY = "shiftplanner:generation-job";

function dateClass(value: string): string {
  const weekday = new Date(`${value}T00:00:00`).getDay();
  return weekday === 0 ? "is-sunday" : weekday === 6 ? "is-saturday" : "";
}

const weekdayLabels = ["日", "月", "火", "水", "木", "金", "土"];

function dateLabel(value: string): string {
  const weekday = weekdayLabels[new Date(`${value}T00:00:00`).getDay()];
  return `${value.slice(5).replace("-", "/")}\n${weekday}`;
}

type ExternalNightLeaderPeriod = Pick<
  PeriodDetail,
  "start_date" | "end_date" | "external_night_leaders"
>;

export function buildExternalNightLeaderTopRow(
  period: ExternalNightLeaderPeriod,
  editable = true
): string {
  const leaders = new Map(
    (period.external_night_leaders || []).map((item) => [
      item.target_date,
      item.name || ""
    ])
  );
  const cells = datesBetween(period.start_date, period.end_date)
    .map((date) => {
      const value = leaders.get(date) || "";
      if (!editable) {
        return `<td class="external-night-leader-cell">
          <span class="external-night-leader-value">${escapeHtml(value)}</span>
        </td>`;
      }
      return `<td class="external-night-leader-cell">
        <input class="external-night-leader-input" data-external-leader-date="${escapeHtml(
          date
        )}" value="${escapeHtml(value)}" aria-label="${escapeHtml(
          `${date} 外部夜勤リーダー名`
        )}" placeholder="名前">
      </td>`;
    })
    .join("");
  return `<tr class="external-night-leader-row">
    <th><span>外部夜勤リーダー</span><small>名前</small></th>${cells}
  </tr>`;
}

type PeriodRequest = PeriodDetail["requests"][number];
type PeriodPartWeeklyDefault = PeriodDetail["part_weekly_defaults"][number];
type PeriodPartNthWeekdayDefault = PeriodDetail["part_nth_weekday_defaults"][number];

function pythonWeekday(value: string): number {
  return (new Date(`${value}T00:00:00`).getDay() + 6) % 7;
}

function partDefaultKey(employeeId: string, weekday: number): string {
  return `${employeeId}:${weekday}`;
}

function nthWeekdayInMonth(value: string): number {
  return Math.floor((new Date(`${value}T00:00:00`).getDate() - 1) / 7) + 1;
}

function partNthDefaultKey(employeeId: string, nth: number, weekday: number): string {
  return `${employeeId}:${nth}:${weekday}`;
}

function buildPartDefaultMap(
  defaults: PeriodDetail["part_weekly_defaults"] = []
): Map<string, PeriodPartWeeklyDefault> {
  return new Map(
    defaults.map((item) => [partDefaultKey(item.employee_id, item.weekday), item])
  );
}

function buildPartNthDefaultMap(
  defaults: PeriodDetail["part_nth_weekday_defaults"] = []
): Map<string, PeriodPartNthWeekdayDefault> {
  return new Map(
    defaults.map((item) => [
      partNthDefaultKey(item.employee_id, item.nth, item.weekday),
      item
    ])
  );
}

function requestValueFromPartDefault(
  defaultItem: PeriodPartWeeklyDefault | PeriodPartNthWeekdayDefault | undefined
): string | null {
  if (!defaultItem) return null;
  if (!defaultItem.request_type) return "";
  if (defaultItem.request_type === "SHIFT") {
    return defaultItem.shift_type_id ? `shift:${defaultItem.shift_type_id}` : "";
  }
  return `request:${defaultItem.request_type}`;
}

function requestDefaultValueForDate(
  employeeId: string,
  targetDate: string,
  weeklyDefaults: Map<string, PeriodPartWeeklyDefault>,
  nthDefaults: Map<string, PeriodPartNthWeekdayDefault>
): string | null {
  const weekday = pythonWeekday(targetDate);
  const nthDefault = nthDefaults.get(
    partNthDefaultKey(employeeId, nthWeekdayInMonth(targetDate), weekday)
  );
  if (nthDefault) return requestValueFromPartDefault(nthDefault);
  return requestValueFromPartDefault(weeklyDefaults.get(partDefaultKey(employeeId, weekday)));
}

function requestValueFromRequest(request: PeriodRequest | undefined): string {
  if (!request) return "";
  if (request.request_type === "SHIFT") {
    return request.shift_type_id ? `shift:${request.shift_type_id}` : "";
  }
  return `request:${request.request_type}`;
}

export function isRequestValueHighlighted(
  employee: Employee,
  targetDate: string,
  value: string,
  defaults: Map<string, PeriodPartWeeklyDefault>,
  nthDefaults: Map<string, PeriodPartNthWeekdayDefault> = new Map()
): boolean {
  const defaultValue = requestDefaultValueForDate(
    employee.id,
    targetDate,
    defaults,
    nthDefaults
  );
  if (defaultValue !== null) return value !== defaultValue;
  return Boolean(value);
}

export function requestMatchesShift(request: PeriodRequest, shift: ShiftType): boolean {
  if (request.request_type === "SHIFT") return request.shift_type_id === shift.id;
  if (request.request_type === "OFF") return shift.category === "REST";
  if (request.request_type === "PAID_LEAVE") {
    return shift.category === "PAID_LEAVE" || shift.paid_leave_units > 0;
  }
  if (request.request_type === "GENERIC_NIGHT") return shift.category === "NIGHT";
  return false;
}

function requestCell(
  request: PeriodDetail["requests"][number] | undefined,
  shifts: ShiftType[]
): GridCell {
  if (!request) return { value: "", display: "" };
  if (request.request_type === "OFF") {
    return { value: "request:OFF", display: "休", className: "shift-REST" };
  }
  if (request.request_type === "PAID_LEAVE" && !request.shift_type_id) {
    return {
      value: "request:PAID_LEAVE",
      display: "有休",
      className: "shift-PAID_LEAVE"
    };
  }
  if (request.request_type === "GENERIC_NIGHT") {
    return { value: "request:GENERIC_NIGHT", display: "夜", className: "shift-NIGHT" };
  }
  const shift = shifts.find((item) => item.id === request.shift_type_id);
  return shift
    ? {
        value: `shift:${shift.id}`,
        display: shiftDisplay(shift),
        className: `shift-${shift.category}`,
        title: shiftTitle(shift)
      }
    : { value: "", display: "" };
}

export function requestCellFromValue(value: string | null, shifts: ShiftType[]): GridCell {
  if (!value) return { value: "", display: "" };
  if (value === "request:OFF") {
    return { value, display: "休", className: "shift-REST" };
  }
  if (value === "request:PAID_LEAVE") {
    return { value, display: "有休", className: "shift-PAID_LEAVE" };
  }
  if (value === "request:GENERIC_NIGHT") {
    return { value, display: "夜", className: "shift-NIGHT" };
  }
  if (!value.startsWith("shift:")) return { value: "", display: "" };
  const shift = shifts.find((item) => item.id === value.slice(6));
  return shift
    ? {
        value,
        display: shiftDisplay(shift),
        className: `shift-${shift.category}`,
        title: shiftTitle(shift)
      }
    : { value: "", display: "" };
}

function shiftCell(shift: ShiftType, fixed = false): GridCell {
  return {
    value: shift.id,
    display: shiftDisplay(shift),
    className: `shift-${shift.category}`,
    title: shiftTitle(shift),
    fixed
  };
}

type ReviewedVersion = Version & {
  condition_changes?: Array<{label: string; before: string; after: string}> | null;
};

export function conditionDiff(version: Pick<ReviewedVersion, "condition_changes">): string {
  const changes = version.condition_changes;
  if (!changes) return "旧版のため条件差分は不明です。";
  return changes.length
    ? changes.map(c => `${c.label}: ${c.before} → ${c.after}`).join("\n")
    : "保存時からの条件変更はありません。";
}

type RepairChange = {
  employee_id?: string;
  target_date: string;
  to_request_type?: string | null;
};


export class ScheduleFeature {
  private gridIds = {request: [] as string[], schedule: [] as string[]};
  private repairs: RepairChange[][] = [];

  private refreshRepairs(): void {
    if (!this.repairs.length) return;
    const values = this.requestGrid?.values;
    byId("warning-list").querySelectorAll<HTMLElement>("[data-repair]").forEach((badge, index) => {
      const changes = this.repairs[index];
      const done = changes?.length && changes.every(change => {
        const id = change.employee_id;
        if (!id || !this.gridIds.request.includes(id)) return false;
        const value = values?.[id + ":" + change.target_date]?.value;
        if (change.to_request_type === "PAID_LEAVE") return value === "request:PAID_LEAVE";
        if (change.to_request_type !== null) return false;
        return value === "" || this.period?.requests.some(r => r.employee_id === id &&
          r.target_date === change.target_date && r.source === "PART_DEFAULT" &&
          value === requestCell(r, this.options.shifts()).value);
      });
      badge.textContent = done ? "修正済み" : "";
    });
  }
  private saving = false;

  async savePending(): Promise<boolean> {
    if (this.saving) return false;
    const requests = this.requestGrid?.dirty || this.externalNightLeadersDirty();
    const edits = this.scheduleGrid?.dirty;
    if (!requests && !edits) return true;
    if (!this.period || (requests && !this.requestGrid) || (edits && !this.version)) return false;
    this.saving = true;
    const workspace = byId("period-workspace");
    workspace.inert = true;
    try {
      if (edits && !(await this.saveScheduleEdits(Boolean(requests)))) return false;
      if (requests) await this.saveRequests();
      return true;
    } catch (error) {
      setInlineError("schedule-action-error", error instanceof Error ? error.message : "保存できませんでした。");
      return false;
    } finally {
      workspace.inert = false;
      this.saving = false;
    }
  }

  private showGrid(schedule: boolean): void {
    const source = byId(schedule ? "request-grid" : "schedule-grid");
    const target = byId(schedule ? "schedule-grid" : "request-grid");
    const position = source.closest("section")!.hidden ? null : [source.scrollLeft, source.scrollTop];
    for (const name of ["request", "schedule"]) {
      const active = (name === "schedule") === schedule;
      byId(name + "-grid").closest("section")!.hidden = !active;
      byId("show-" + name).setAttribute("aria-pressed", String(active));
    }
    if (position && target.querySelector("table")) {
      const focused = source.querySelector<HTMLElement>('[data-grid-row][tabindex="0"]');
      const id = this.gridIds[schedule ? "request" : "schedule"][Number(focused?.dataset.gridRow)];
      const row = this.gridIds[schedule ? "schedule" : "request"].indexOf(id);
      // Both grids use the same period dates in chronological order.
      const column = Number(focused?.dataset.gridColumn);
      if (row >= 0 && Number.isInteger(column) && (schedule || !this.requestSelectionMode)) {
        const cell = target.querySelector<HTMLButtonElement>(
          `[data-grid-row="${row}"][data-grid-column="${column}"]`
        );
        if (!schedule) this.requestGrid?.setStartEditOnCellClick(false);
        try {
          cell?.click();
        } finally {
          if (!schedule) this.requestGrid?.setStartEditOnCellClick(true);
        }
      }
      [target.scrollLeft, target.scrollTop] = position;
    }
  }

  private showResults(open = true): void {
    byId("schedule-results").hidden = !open;
    byId("toggle-results").setAttribute("aria-expanded", String(open));
  }

  private async review(exportExcel: boolean): Promise<void> {
    const version = this.version;
    if (!version) return;
    try {
      const latest = await api<ReviewedVersion>(`/api/versions/${version.id}`);
      if (version !== this.version) return;
      this.version = latest;
      this.renderWarnings();
      this.showResults();
      const errors = latest.current_rule_errors || [];
      const message = [conditionDiff(latest), ...errors].join("\n");
      if (exportExcel && await confirmAction(`第${latest.version_number}版（未保存の変更は含みません）\n${message}\nExcel出力しますか？`, "Excel出力") && this.version === latest)
        window.location.assign(byId<HTMLAnchorElement>("export-version").href);
    } catch (error) {
      setInlineError("schedule-action-error", String(error));
    }
  }
  private options: ScheduleFeatureOptions;
  private period: PeriodDetail | null = null;
  private version: Version | null = null;
  private requestGrid: ExcelGrid | null = null;
  private scheduleGrid: ExcelGrid | null = null;
  private requestSelectionMode = false;
  private selectedScheduleCell: { employeeId: string; targetDate: string } | null = null;
  private generationPollTimer: number | null = null;
  private generationJobId: string | null = null;
  private diagnosticId = "";
  private diagnosticEpoch = 0;
  private improvementId = "";
  private initialVersionId = "";

  private invalidateSearches(): void {
    this.invalidateDiagnosis();
    const id = this.improvementId || this.generationJobId;
    if (!id) return;
    this.improvementId = "";
    this.initialVersionId = "";
    this.clearGenerationJob();
    this.setGenerateRunning(false);
    byId("adopt-improvement").classList.add("hidden");
    byId("generate-status").textContent = "条件変更のため探索を停止しました。";
    void api(`/api/generation-jobs/${id}/stop`, {method: "POST"}).catch(() =>
      setInlineError("schedule-action-error", "停止を確認できません。保存版を確認してください。"));
  }

  private invalidateDiagnosis(): void {
    this.diagnosticEpoch++;
    if (!this.diagnosticId) return;
    const id = this.diagnosticId;
    this.diagnosticId = "";
    byId("diagnosis-stale").hidden = !byId("warning-list").textContent;
    this.renderGenerationRelaxationCandidates([]);
    byId("diagnose-status").textContent = "診断結果を無効にしました。";
    void api(`/api/diagnostic-jobs/${id}`, {method: "DELETE"}).catch(() => {});
  }
  private absenceRelaxationCandidates: AbsenceRelaxationCandidate[] = [];
  private generationRelaxationCandidates: StaffingGroupRelaxationCandidate[] = [];
  private externalNightLeaderDraft = new Map<string, string>();
  private externalNightLeaderBaseline = new Map<string, string>();

  constructor(options: ScheduleFeatureOptions) {
    this.options = options;
  }

  initialize(): void {
    this.bindActions();
    this.showGrid(false);
    const panel = byId("schedule-title").closest("section")!;
    const reasons = document.createElement("p");
    reasons.className = "text-sm";
    byId("period-workspace").before(reasons);
    const updateReasons = () => {
      const labels = Array.from(panel.querySelectorAll<HTMLButtonElement>("button:disabled:not(.hidden)"))
        .filter(button => !button.closest("[hidden]:not([data-panel]), .hidden"))
        .map(button => {
          const reason = !this.period ? "対象期間を選択してください"
            : button.id === "save-schedule-edits" && this.version ? "変更がありません。勤務表を編集してください"
            : /undo|redo/.test(button.id) ? "操作履歴がありません"
            : button.id.includes("relaxation") ? "候補がないか生成中です"
            : button.id === "diagnose-schedule" ? "診断中です"
            : /generate-schedule|adopt-improvement/.test(button.id) ? "処理中です"
            : "保存版を選択してください";
          button.title = reason;
          return button.textContent + "：" + reason;
        });
      reasons.textContent = labels.join(" / ");
    };
    new MutationObserver(updateReasons).observe(panel, {
      subtree: true, attributes: true, attributeFilter: ["disabled", "hidden"]
    });
    updateReasons();
    window.addEventListener("shiftplanner:inputs-saved", () => this.invalidateSearches());
    window.addEventListener("shiftplanner:draftchange", () => {
      if ((this.diagnosticId || this.improvementId || this.generationJobId) && hasDirtyDrafts())
        this.invalidateSearches();
    });
    const adopt = byId<HTMLButtonElement>("adopt-improvement");
    adopt.onclick = async () => {
      const id = this.improvementId;
      if (!id || !this.period || this.version?.id !== this.initialVersionId || hasDirtyDrafts()) return;
      adopt.disabled = true;
      try {
        const result = await api<{version: Version}>(`/api/generation-jobs/${id}/adopt`, {
          method: "POST", body: JSON.stringify({version_id: this.initialVersionId})
        });
        if (id !== this.improvementId || hasDirtyDrafts()) return;
        adopt.classList.add("hidden");
        this.improvementId = "";
        await this.loadPeriod(this.period.id, false, result.version.id);
        byId("generate-status").textContent = "改善版を新版として保存しました。";
      } catch (error) {
        setInlineError("schedule-action-error", String(error));
      } finally {
        adopt.disabled = false;
      }
    };
    registerDirtyProvider(
      "schedule-external-night-leaders",
      "勤務希望",
      () => this.externalNightLeadersDirty(),
      () => this.resetExternalNightLeaderDraft()
    );
    this.renderPeriodOptions();
    this.renderShiftTools();
    this.setPeriodActionAvailability(false);
    this.setVersionActionAvailability(false);
    this.setRequestSelectionMode(false);
    const now = new Date();
    byId<HTMLInputElement>("period-year").value = String(now.getFullYear());
    byId<HTMLSelectElement>("period-month").value = String(now.getMonth() + 1);
    this.restoreGenerationJob();
  }

  async restore(): Promise<void> {
    const persisted = loadPersistedUi();
    const periodId = new URLSearchParams(location.search).get("period") || persisted.periodId;
    if (periodId && this.options.periods().some((period) => period.id === periodId)) {
      byId<HTMLSelectElement>("period-select").value = periodId;
      await this.loadPeriod(periodId, false);
    }
  }

  async applyUrlState(periodId?: string, versionId?: string): Promise<void> {
    if (!periodId) {
      byId<HTMLSelectElement>("period-select").value = "";
      await this.loadPeriod("", false);
      return;
    }
    if (periodId !== this.period?.id) {
      byId<HTMLSelectElement>("period-select").value = periodId;
      await this.loadPeriod(periodId, false, versionId);
      return;
    }
    if (versionId !== (this.version?.id || undefined)) {
      byId<HTMLSelectElement>("version-select").value = versionId || "";
      await this.loadVersion(versionId || "", false);
    }
  }

  refreshBootstrap(): void {
    this.renderPeriodOptions();
    this.renderShiftTools();
    if (this.period) {
      void this.loadPeriod(this.period.id, false);
    }
  }

  private employeesForGrid(): Employee[] {
    return this.options
      .employees()
      .filter((employee) =>
        this.period ? employeeOverlapsPeriod(employee, this.period) : true
      )
      .sort((a, b) => a.display_order - b.display_order);
  }

  private activeEmployeesForActions(): Employee[] {
    return this.options
      .employees()
      .filter(
        (employee) =>
          employee.active &&
          (this.period ? employeeOverlapsPeriod(employee, this.period) : true)
      )
      .sort((a, b) => a.display_order - b.display_order);
  }

  private gridRows(employees = this.employeesForGrid()) {
    return employees.map((employee) => ({
      id: employee.id,
      label: employee.name
    }));
  }

  private gridColumns(period: PeriodDetail) {
    return datesBetween(period.start_date, period.end_date).map((date) => ({
      id: date,
      label: dateLabel(date),
      className: dateClass(date)
    }));
  }

  private externalNightLeaderTopRow(period: PeriodDetail, editable = true): string {
    if (!editable) return buildExternalNightLeaderTopRow(period, false);
    return buildExternalNightLeaderTopRow(
      {
        start_date: period.start_date,
        end_date: period.end_date,
        external_night_leaders: Array.from(
          this.externalNightLeaderDraft,
          ([target_date, name]) => ({ target_date, name, note: null })
        )
      },
      true
    );
  }

  private externalNightLeaderEntries(values: Map<string, string>): string {
    return JSON.stringify(
      [...values.entries()]
        .map(([targetDate, name]) => [targetDate, name.trim()] as const)
        .filter(([, name]) => Boolean(name))
        .sort(([left], [right]) => left.localeCompare(right))
    );
  }

  private externalNightLeadersDirty(): boolean {
    return (
      this.externalNightLeaderEntries(this.externalNightLeaderDraft) !==
      this.externalNightLeaderEntries(this.externalNightLeaderBaseline)
    );
  }

  private resetExternalNightLeaderDraft(): void {
    this.externalNightLeaderDraft = new Map(this.externalNightLeaderBaseline);
    document
      .querySelectorAll<HTMLInputElement>("[data-external-leader-date]")
      .forEach((input) => {
        input.value =
          this.externalNightLeaderDraft.get(input.dataset.externalLeaderDate || "") || "";
      });
    notifyDirtyProvidersChanged();
  }

  private initializeExternalNightLeaderDraft(period: PeriodDetail | null): void {
    const values = new Map(
      (period?.external_night_leaders || []).map((item) => [
        item.target_date,
        item.name || ""
      ])
    );
    this.externalNightLeaderDraft = new Map(values);
    this.externalNightLeaderBaseline = new Map(values);
    notifyDirtyProvidersChanged();
  }

  private renderPeriodOptions(): void {
    const select = byId<HTMLSelectElement>("period-select");
    const selected = select.value;
    select.innerHTML = `<option value="">選択してください</option>${this.options
      .periods()
      .map(
        (period) =>
          `<option value="${escapeHtml(period.id)}">${escapeHtml(
            `${period.start_date} - ${period.end_date}`
          )}</option>`
      )
      .join("")}`;
    if (this.options.periods().some((period) => period.id === selected)) {
      select.value = selected;
    }
  }

  private renderShiftTools(): void {
    const request = byId<HTMLSelectElement>("request-fill-shift");
    request.innerHTML = `<option value="">希望なし</option>
      <option value="request:OFF">休</option>
      <option value="request:PAID_LEAVE">有休</option>
      <option value="request:GENERIC_NIGHT">夜</option>
      ${this.options
        .shifts()
        .filter((shift) => shift.active)
        .sort((a, b) => a.display_order - b.display_order)
        .map(
          (shift) =>
            `<option value="shift:${escapeHtml(shift.id)}" title="${escapeHtml(
              shiftTitle(shift)
            )}">${escapeHtml(shiftDisplay(shift))}</option>`
        )
        .join("")}`;
    byId<HTMLSelectElement>("schedule-fill-shift").innerHTML = this.options
      .shifts()
      .filter((shift) => shift.active)
      .sort((a, b) => a.display_order - b.display_order)
      .map(
        (shift) =>
          `<option value="${escapeHtml(shift.id)}" title="${escapeHtml(
            shiftTitle(shift)
          )}">${escapeHtml(shiftDisplay(shift))}</option>`
      )
      .join("");
  }

  private async loadPeriod(
    periodId: string,
    updateHistory = true,
    preferredVersionId?: string | null
  ): Promise<void> {
    const previousGrid = byId(byId("show-request").getAttribute("aria-pressed") === "true"
      ? "request-grid" : "schedule-grid");
    const position = this.period?.id === periodId ? [previousGrid.scrollLeft, previousGrid.scrollTop] : null;
    if (this.period && this.period.id !== periodId) {
      this.invalidateSearches();
      this.repairs = [];
      byId("warning-list").querySelectorAll("[data-repair]").forEach(badge => badge.remove());
    }
    this.requestGrid?.destroy();
    this.requestGrid = null;
    this.scheduleGrid?.destroy();
    this.scheduleGrid = null;
    this.selectedScheduleCell = null;
    this.version = null;
    this.clearStaffingWarnings();
    this.options.onVersionChanged(null);
    this.setVersionActionAvailability(false);
    this.renderScheduleSummaryEmpty();
    this.renderDailyShiftCountsEmpty();
    if (!periodId) {
      this.period = null;
      this.initializeExternalNightLeaderDraft(null);
      this.options.onPeriodChanged(null);
      this.setPeriodActionAvailability(false);
      byId<HTMLSelectElement>("version-select").innerHTML =
        '<option value="">未生成</option>';
      byId("request-grid").innerHTML = "";
      byId("schedule-grid").innerHTML =
        '<div class="empty-state">生成済みの版がありません。</div>';
      const requestTemplate = byId<HTMLAnchorElement>("request-template-link");
      requestTemplate.href = "#";
      requestTemplate.classList.add("pointer-events-none", "opacity-50");
      byId("period-empty").hidden = false;
      byId("period-workspace").hidden = true;
      return;
    }
    this.period = await api<PeriodDetail>(`/api/periods/${periodId}`);
    this.initializeExternalNightLeaderDraft(this.period);
    this.options.onPeriodChanged(this.period);
    this.setPeriodActionAvailability(true);
    byId("period-empty").hidden = true;
    byId("period-workspace").hidden = false;
    persistUi({ periodId });
    if (updateHistory) writeUrlState({ periodId, versionId: undefined });
    byId<HTMLAnchorElement>("request-template-link").href =
      `/api/periods/${periodId}/excel/request-template`;
    byId("request-template-link").classList.remove("pointer-events-none", "opacity-50");
    this.renderRequestGrid();
    await this.renderVersions(preferredVersionId);
    this.renderVersionActionOptions();
    if (position) {
      const grid = byId(this.version ? "schedule-grid" : "request-grid");
      [grid.scrollLeft, grid.scrollTop] = position;
    }
  }

  private renderRequestGrid(): void {
    if (!this.period) return;
    this.requestGrid?.destroy();
    const employees = this.employeesForGrid();
    const employeesById = new Map(employees.map((employee) => [employee.id, employee]));
    const partDefaults = buildPartDefaultMap(this.period.part_weekly_defaults);
    const partNthDefaults = buildPartNthDefaultMap(
      this.period.part_nth_weekday_defaults || []
    );
    const requestMap = new Map(
      this.period.requests.map((item) => [`${item.employee_id}:${item.target_date}`, item])
    );
    const values: Record<string, GridCell> = {};
    for (const employee of employees) {
      for (const date of datesBetween(this.period.start_date, this.period.end_date)) {
        const request = requestMap.get(`${employee.id}:${date}`);
        const displayedValue = request && request.source !== "PART_DEFAULT"
          ? requestCell(request, this.options.shifts())
          : requestCellFromValue(
              requestDefaultValueForDate(employee.id, date, partDefaults, partNthDefaults),
              this.options.shifts()
            );
        values[`${employee.id}:${date}`] = employeeAvailableOnDate(employee, date)
          ? displayedValue
          : { value: "", display: "" };
      }
    }
    this.gridIds.request = employees.map(e => e.id);
    this.requestGrid = new ExcelGrid({
      key: `requests:${this.period.id}`,
      label: "勤務希望",
      container: byId("request-grid"),
      rows: this.gridRows(employees),
      columns: this.gridColumns(this.period),
      values,
      topRowsHtml: () => this.externalNightLeaderTopRow(this.period!),
      startEditOnCellClick: !this.requestSelectionMode,
      rangeSelectionMode: this.requestSelectionMode,
      highlightCell: (cell, employeeId, targetDate) => {
        const employee = employeesById.get(employeeId);
        return employee
          ? isRequestValueHighlighted(
              employee,
              targetDate,
              cell.value,
              partDefaults,
              partNthDefaults
            )
          : Boolean(cell.value);
      },
      resolvePaste: (text, row, column) =>
        resolveShiftPaste(text, row, column, {
          mode: "request",
          employees,
          shifts: this.options.shifts()
        }),
      isCellEditable: (employeeId, targetDate) => {
        const employee = employeesById.get(employeeId);
        return Boolean(employee && employeeAvailableOnDate(employee, targetDate));
      },
      onStatus: (status) => this.renderGridStatus("request", status)
    });
    this.refreshRepairs();
  }

  private renderGridStatus(prefix: "request" | "schedule", status: GridStatus): void {
    if (prefix === "schedule") {
      byId<HTMLButtonElement>("save-schedule-edits").disabled = !this.version || !status.dirty;
    }
    if (prefix === "request") this.refreshRepairs();
    if (status.dirty) this.invalidateSearches();
    byId(`${prefix}-status`).textContent = `選択 ${status.selected} / 未保存 ${status.dirty} / エラー ${status.errors}`;
    setInlineError(
      prefix === "request" ? "request-error" : "schedule-edit-error",
      status.errorMessages.join("\n")
    );
    byId<HTMLButtonElement>(`${prefix}-undo`).disabled = !status.canUndo;
    byId<HTMLButtonElement>(`${prefix}-redo`).disabled = !status.canRedo;
  }

  private setRequestSelectionMode(enabled: boolean): void {
    this.requestSelectionMode = enabled;
    this.requestGrid?.setRangeSelectionMode(enabled);
    this.requestGrid?.setStartEditOnCellClick(!enabled);
    const button = byId<HTMLButtonElement>("request-range-mode");
    button.setAttribute("aria-pressed", String(enabled));
    button.classList.toggle("is-active", enabled);
    button.textContent = enabled ? "複数選択中" : "複数選択";
  }

  private async renderVersions(preferredId?: string | null): Promise<void> {
    if (!this.period) return;
    this.renderScheduleSummaryEmpty();
    this.renderDailyShiftCountsEmpty();
    const select = byId<HTMLSelectElement>("version-select");
    const persisted = loadPersistedUi().versionId;
    const versions = [...this.period.versions].sort(
      (a, b) => b.version_number - a.version_number
    );
    select.innerHTML = `<option value="">未生成</option>${versions
      .map(
        (version) =>
          `<option value="${escapeHtml(version.id)}">第${version.version_number}版 / ${escapeHtml(
            version.status
          )} / ${escapeHtml(version.solver_status)}</option>`
      )
      .join("")}`;
    const selected =
      preferredId === null
        ? ""
        : preferredId ||
          (persisted && versions.some((version) => version.id === persisted) ? persisted : "") ||
          versions[0]?.id;
    if (selected) {
      select.value = selected;
      await this.loadVersion(selected, false);
      writeUrlState({ periodId: this.period.id, versionId: selected }, "replace");
    } else {
      select.value = "";
      this.version = null;
      this.clearStaffingWarnings();
      this.options.onVersionChanged(null);
      this.setVersionActionAvailability(false);
      this.renderScheduleSummaryEmpty();
      this.renderDailyShiftCountsEmpty();
      writeUrlState({ periodId: this.period.id, versionId: undefined }, "replace");
      byId("schedule-grid").innerHTML =
        '<div class="empty-state">勤務希望を反映するには再生成してください。</div>';
    }
  }

  private async loadVersion(versionId: string, updateHistory = true): Promise<void> {
    if (this.initialVersionId && versionId !== this.initialVersionId) this.invalidateSearches();
    this.scheduleGrid?.destroy();
    this.scheduleGrid = null;
    if (!versionId) {
      this.version = null;
      this.clearStaffingWarnings();
      this.options.onVersionChanged(null);
      this.setVersionActionAvailability(false);
      this.renderScheduleSummaryEmpty();
      this.renderDailyShiftCountsEmpty();
      byId("schedule-grid").innerHTML =
        '<div class="empty-state">生成済みの版がありません。</div>';
      return;
    }
    this.version = await api<Version>(`/api/versions/${versionId}`);
    this.options.onVersionChanged(this.version);
    this.setVersionActionAvailability(true);
    persistUi({ versionId });
    if (updateHistory) writeUrlState({ versionId });
    const link = byId<HTMLAnchorElement>("export-version");
    link.href = `/api/versions/${versionId}/excel`;
    link.classList.remove("pointer-events-none", "opacity-50");
    this.renderScheduleGrid();
    this.renderWarnings();
    this.showGrid(true);
  }

  private renderScheduleGrid(): void {
    if (!this.period || !this.version?.assignments) {
      this.renderScheduleSummaryEmpty();
      this.renderDailyShiftCountsEmpty();
      return;
    }
    this.scheduleGrid?.destroy();
    this.selectedScheduleCell = null;
    const assignments = new Map(
      this.version.assignments.map((item) => [`${item.employee_id}:${item.target_date}`, item])
    );
    const changedAssignmentKeys = new Set(
      this.version.assignments
        .filter((item) => item.is_changed_from_parent || item.is_changed_from_absence_base)
        .map((item) => `${item.employee_id}:${item.target_date}`)
    );
    const employees = employeesForSavedVersion(
      this.options.employees(),
      this.version.assignments,
      this.period
    );
    const allEmployeesById = new Map(
      this.options.employees().map((employee) => [employee.id, employee])
    );
    const shiftsById = new Map(this.options.shifts().map((shift) => [shift.id, shift]));
    const requestsByKey = new Map(
      this.period.requests.map((item) => [`${item.employee_id}:${item.target_date}`, item])
    );
    const partDefaults = buildPartDefaultMap(this.period.part_weekly_defaults);
    const partNthDefaults = buildPartNthDefaultMap(
      this.period.part_nth_weekday_defaults || []
    );
    const values: Record<string, GridCell> = {};
    assignments.forEach((assignment, key) => {
      const shift = shiftsById.get(assignment.shift_type_id);
      if (shift) {
        const titleSuffix = assignment.is_extra_early || isExtraEarlyShift(shift)
          ? " / バイト早出"
          : "";
        values[key] = {
          ...shiftCell(shift, assignment.is_manual_fixed),
          display: assignmentDisplaySymbol(assignment, shift),
          title: `${shiftTitle(shift)}${titleSuffix}`
        };
      }
    });
    this.gridIds.schedule = employees.map(e => e.id);
    this.scheduleGrid = new ExcelGrid({
      key: `schedule:${this.version.id}`,
      label: "生成後勤務表",
      container: byId("schedule-grid"),
      rows: this.gridRows(employees),
      columns: this.gridColumns(this.period),
      values,
      topRowsHtml: this.externalNightLeaderTopRow(this.period, false),
      showFixedMark: false,
      cellStateClass: (_cell, employeeId, targetDate) =>
        changedAssignmentKeys.has(`${employeeId}:${targetDate}`)
          ? "is-changed-from-parent"
          : "",
      highlightCell: (cell, employeeId, targetDate) => {
        const request = requestsByKey.get(`${employeeId}:${targetDate}`);
        const employee = allEmployeesById.get(employeeId);
        const shift = shiftsById.get(cell.value);
        return Boolean(
          request &&
            employee &&
            shift &&
            isRequestValueHighlighted(
              employee,
              targetDate,
              requestValueFromRequest(request),
              partDefaults,
              partNthDefaults
            ) &&
            requestMatchesShift(request, shift)
        );
      },
      resolvePaste: async (text, row, column) => {
        const result = await resolveShiftPaste(text, row, column, {
          mode: "schedule",
          employees,
          shifts: this.options.shifts()
        });
        const errors = [...result.errors];
        result.values.forEach((items, rowOffset) => {
          const employee = employees[row + rowOffset];
          if (!employee) return;
          items.forEach((item, columnOffset) => {
            const targetDate = this.gridColumns(this.period!)[column + columnOffset]?.id;
            if (
              item.value &&
              targetDate &&
              !assignments.has(`${employee.id}:${targetDate}`)
            ) {
              errors.push(
                `${savedVersionEmployeeLabel(employee)} ${targetDate}: 割当がないセルは編集できません。`
              );
            }
          });
        });
        if (errors.length) return { ...result, errors };
        const fixed = byId<HTMLInputElement>("schedule-fixed").checked;
        result.values = result.values.map((items) =>
          items.map((item) => ({ ...item, fixed }))
        );
        return result;
      },
      onStatus: (status) => this.renderGridStatus("schedule", status),
      onFocusChange: (cell) => {
        if (!cell || !assignments.has(`${cell.rowId}:${cell.columnId}`)) {
          this.selectedScheduleCell = null;
          return;
        }
        this.selectedScheduleCell = {
          employeeId: cell.rowId,
          targetDate: cell.columnId
        };
      }
    });
    this.renderScheduleSummary();
    this.renderDailyShiftCounts();
  }

  private renderScheduleSummaryEmpty(
    message = "生成済み勤務表を選択すると集計を表示します。"
  ): void {
    byId("schedule-summary").innerHTML = `<div class="schedule-summary-empty">${escapeHtml(
      message
    )}</div>`;
  }

  private renderDailyShiftCountsEmpty(
    message = "生成済み勤務表を選択すると日別勤務数を表示します。"
  ): void {
    byId("schedule-daily-count").innerHTML = `<div class="schedule-daily-count-empty">${escapeHtml(
      message
    )}</div>`;
  }

  private renderScheduleSummary(): void {
    if (!this.period || !this.version?.assignments?.length) {
      this.renderScheduleSummaryEmpty("割当がないため集計を表示できません。");
      return;
    }
    const summary = buildShiftSummary(
      this.options.employees(),
      this.options.shifts(),
      this.version.assignments,
      this.period
    );
    if (!summary.columns.length || !summary.rows.length) {
      this.renderScheduleSummaryEmpty("割当がないため集計を表示できません。");
      return;
    }
    const header = summary.columns
      .map(
        (column) =>
          `<th title="${escapeHtml(`${column.code} ${column.name}`)}">${escapeHtml(
            column.symbol
          )}</th>`
      )
      .join("");
    const body = summary.rows
      .map((row) => {
        const cells = summary.columns
          .map((column) => {
            const value = row.counts[column.id] || 0;
            return `<td>${formatSummaryValue(value)}</td>`;
          })
          .join("");
        return `<tr>
          <th><span>${escapeHtml(savedVersionEmployeeLabel(row.employee))}</span></th>
          ${cells}
        </tr>`;
      })
      .join("");
    byId("schedule-summary").innerHTML = `<div class="schedule-summary-header">
        <h4 id="schedule-summary-title">勤務別集計</h4>
        <p>選択中の保存版を大分類で集計します。</p>
      </div>
      <table class="schedule-summary-table">
        <thead><tr><th>職員</th>${header}</tr></thead>
        <tbody>${body}</tbody>
      </table>`;
  }

  private renderDailyShiftCounts(): void {
    if (!this.period || !this.version?.assignments?.length) {
      this.renderDailyShiftCountsEmpty("割当がないため日別勤務数を表示できません。");
      return;
    }
    const dailyCounts = buildDailyShiftCounts(
      this.period.start_date,
      this.period.end_date,
      this.options.shifts(),
      this.version.assignments,
      this.period.external_night_leaders || [],
      this.options.employees()
    );
    if (!dailyCounts.rows.length) {
      this.renderDailyShiftCountsEmpty("割当がないため日別勤務数を表示できません。");
      return;
    }
    const header = dailyCounts.columns
      .map(
        (column) =>
          `<th class="${escapeHtml(column.className)}">${escapeHtml(column.label)}</th>`
      )
      .join("");
    const body = dailyCounts.rows
      .map((row) => {
        const cells = dailyCounts.columns
          .map(({ target_date }) => `<td>${renderDailyShiftValue(row, target_date)}</td>`)
          .join("");
        return `<tr>
          <th title="${escapeHtml(row.title)}">${escapeHtml(row.symbol)}</th>
          ${cells}
        </tr>`;
      })
      .join("");
    byId("schedule-daily-count").innerHTML = `<div class="schedule-daily-count-header">
        <h4 id="schedule-daily-count-title">日別勤務数</h4>
        <p>休み・有給は人数のみ、その他の勤務は職員名のみ表示します。</p>
      </div>
      <div class="schedule-daily-count-scroll">
        <table class="schedule-daily-count-table">
          <thead><tr><th>勤務</th>${header}</tr></thead>
          <tbody>${body}</tbody>
        </table>
      </div>`;
  }

  private clearStaffingWarnings(): void {
    const panel = document.getElementById("staffing-warnings");
    if (panel) {
      panel.hidden = true;
      panel.replaceChildren();
    }
  }

  private renderWarnings(): void {
    const all = this.version?.warnings || [];
    const fixed = this.version?.staffing_warnings || [];
    const panel = document.getElementById("staffing-warnings");
    const warnings = panel && fixed.length
      ? all.filter(w => w.code !== "FIXED_STAFFING_EXCESS")
      : all;
    this.clearStaffingWarnings();
    if (panel && fixed.length) {
      panel.hidden = false;
      panel.innerHTML = "<strong>固定勤務による人数超過</strong><ul>" +
        fixed.map(w => `<li>${escapeHtml(w.message)}</li>`).join("") + "</ul>";
    }
    const currentRuleErrors = this.version?.current_rule_errors || [];
    const currentRuleHtml = currentRuleErrors.length
      ? `<div class="mb-3 rounded-md border border-red-300 bg-red-50 px-3 py-2">
          <strong>この保存版は現在ルールでは無効です。</strong>
          <ul class="mt-2 list-disc pl-5">${currentRuleErrors
            .map((message) => `<li>${escapeHtml(message)}</li>`)
            .join("")}</ul>
        </div>`
      : "";
    const warningHtml = warnings.length
      ? `<ul class="space-y-2">${warnings
          .map(
            (warning) =>
              `<li class="rounded-md border border-amber-300 bg-amber-50 px-3 py-2"><strong>${escapeHtml(
                warning.severity
              )}</strong> ${escapeHtml(warning.message)}</li>`
          )
          .join("")}</ul>`
      : fixed.length ? "<p>固定勤務の超過は勤務表の下に表示しています。</p>" : "<p>警告はありません。</p>";
    const review = byId("version-review");
    const alert = byId("condition-alert");
    const changes = this.version?.condition_changes;
    alert.hidden = changes?.length === 0 && !currentRuleErrors.length;
    alert.textContent = [
      changes == null ? "旧版のため生成時の条件と比較できません。" :
        changes.length ? `生成後に条件が${changes.length}件変わりました。以前の勤務表を表示しています。` : "",
      currentRuleErrors.length ? `現在の条件に合わない箇所が${currentRuleErrors.length}件あります。` : "",
      "「警告・診断」で詳細を確認してください。"
    ].join("");
    review.innerHTML = `<p style="white-space:pre-wrap">${escapeHtml(conditionDiff(this.version as ReviewedVersion))}</p>${currentRuleHtml}${warningHtml}`;
    if (currentRuleErrors.length) this.showResults();
  }

  private renderVersionActionOptions(): void {
    if (!this.period) return;
    const employeeOptions = this.activeEmployeesForActions()
      .map(
        (employee) =>
          `<option value="${escapeHtml(employee.id)}">${escapeHtml(
            employee.name
          )}</option>`
      )
      .join("");
    byId<HTMLSelectElement>("absence-employee").innerHTML = employeeOptions;
    byId<HTMLSelectElement>("local-employee").innerHTML =
      `<option value="">全職員</option>${employeeOptions}`;
    ["absence-start", "absence-end", "local-start", "local-end"].forEach((id) => {
      const input = byId<HTMLInputElement>(id);
      input.min = this.period!.start_date;
      input.max = this.period!.end_date;
    });
    byId<HTMLInputElement>("absence-start").value = "";
    byId<HTMLInputElement>("absence-end").value = "";
    byId<HTMLInputElement>("local-start").value = this.period.start_date;
    byId<HTMLInputElement>("local-end").value = this.period.end_date;
  }

  private setPeriodActionAvailability(available: boolean): void {
    byId<HTMLButtonElement>("delete-period").disabled = !available;
    byId<HTMLButtonElement>("generate-schedule").disabled = !available;
    byId<HTMLButtonElement>("diagnose-schedule").disabled = !available;
  }

  private setVersionActionAvailability(available: boolean): void {
    if (!available) byId("condition-alert").hidden = true;
    byId<HTMLButtonElement>("finalize-version").disabled = !available;
    if (!available) {
      byId("version-review").textContent = "保存版が選択されていません。";
      this.showGrid(false);
    }
    for (const id of ["recheck-version", "schedule-fill", "save-schedule-edits", "open-absence", "open-local-regenerate"])
      byId<HTMLButtonElement>(id).disabled = !available;
    const link = byId<HTMLAnchorElement>("export-version");
    link.setAttribute("aria-disabled", String(!available));
    link.title = available ? "" : "保存版を選択してください";
    if (!available) {
      link.href = "#";
      link.classList.add("pointer-events-none", "opacity-50");
    }
  }

  private requestFillCell(value: string): GridCell {
    if (value === "request:OFF") {
      return { value, display: "休", className: "shift-REST" };
    }
    if (value === "request:PAID_LEAVE") {
      return { value, display: "有休", className: "shift-PAID_LEAVE" };
    }
    if (value === "request:GENERIC_NIGHT") {
      return { value, display: "夜", className: "shift-NIGHT" };
    }
    const shift = this.options.shifts().find((item) => `shift:${item.id}` === value);
    return shift
      ? {
          value,
          display: shiftDisplay(shift),
          className: `shift-${shift.category}`,
          title: shiftTitle(shift)
        }
      : { value: "", display: "" };
  }

  private async saveRequests(): Promise<void> {
    if (!this.period || !this.requestGrid) return;
    const employeesById = new Map(this.employeesForGrid().map((employee) => [employee.id, employee]));
    const payload = Object.entries(this.requestGrid.values)
      .filter(([, cell]) => cell.value)
      .filter(([key]) => {
        const separator = key.lastIndexOf(":");
        const employeeId = key.slice(0, separator);
        const targetDate = key.slice(separator + 1);
        const employee = employeesById.get(employeeId);
        return Boolean(employee && employeeAvailableOnDate(employee, targetDate));
      })
      .map(([key, cell]) => {
        const separator = key.lastIndexOf(":");
        const employee_id = key.slice(0, separator);
        const target_date = key.slice(separator + 1);
        if (cell.value.startsWith("shift:")) {
          return {
            employee_id,
            target_date,
            request_type: "SHIFT",
            shift_type_id: cell.value.slice(6),
            note: null
          };
        }
        return {
          employee_id,
          target_date,
          request_type: cell.value.slice(8),
          shift_type_id: null,
          note: null
        };
      });
    const externalLeaders = Array.from(this.externalNightLeaderDraft)
      .map(([target_date, name]) => ({
        target_date,
        name: name.trim(),
        note: null
      }))
      .filter((item) => item.target_date && item.name);
    const requestResult = await api<{
      updated: number;
      holiday_adjustments?: unknown[];
      holiday_adjustment_message?: string;
      paid_leave_adjustments?: unknown[];
      paid_leave_adjustment_message?: string;
      ban_overrides?: Array<{ message?: string }>;
    }>(`/api/periods/${this.period.id}/requests`, {
      method: "PUT",
      body: JSON.stringify({
        requests: payload,
        external_night_leaders: externalLeaders
      })
    });
    this.externalNightLeaderBaseline = new Map(this.externalNightLeaderDraft);
    notifyDirtyProvidersChanged();
    const adjustmentMessages = [
      requestResult.holiday_adjustment_message,
      requestResult.paid_leave_adjustment_message
    ].filter(Boolean);
    const adjustmentMessage = adjustmentMessages.length
      ? `${adjustmentMessages.join(" ")} `
      : "";
    const banOverrideMessage = (requestResult.ban_overrides || [])
      .map((item) => item.message)
      .filter((message): message is string => Boolean(message))
      .join("\n");
    showMessage(
      `勤務希望を保存しました。${adjustmentMessage}反映するには再生成してください。` +
        (banOverrideMessage ? `\n${banOverrideMessage}` : "")
    );
    await this.loadPeriod(this.period.id, false, this.version?.id ?? null);
    this.showGrid(false);
  }

  private async saveScheduleEdits(deferReload = false): Promise<boolean> {
    if (!this.version || !this.scheduleGrid) return false;
    const changes = this.scheduleGrid.changedCells();
    if (!changes.length) return true;
    if (changes.some((change) => !change.after.value)) {
      setInlineError(
        "schedule-edit-error",
        "勤務表は空欄にできません。休みにする場合は休みの勤務区分を設定してください。"
      );
      this.showGrid(true);
      return false;
    }
    const result = await api<{ version: Version }>(`/api/versions/${this.version.id}/edit`, {
      method: "POST",
      body: JSON.stringify({
        reason: `勤務表一括編集 ${changes.length}セル`,
        edits: changes.map((change) => ({
          employee_id: change.rowId,
          target_date: change.columnId,
          shift_type_id: change.after.value,
          fixed: change.after.fixed ?? true
        }))
      })
    });
    showMessage(`${changes.length}セルの変更を1つの新版として保存しました。`);
    this.scheduleGrid.commit();
    if (deferReload) this.version = result.version;
    else if (this.period) {
      await this.loadPeriod(this.period.id, false, result.version.id);
    }
    return true;
  }

  private openAbsenceDialog(): void {
    if (!this.version) return;
    setInlineError("schedule-edit-error", "");
    setInlineError("absence-error", "");
    byId("absence-status").textContent = "";
    this.renderAbsenceRelaxationCandidates([]);
    const selected = this.selectedScheduleCell;
    const hasAssignment = Boolean(
      selected &&
        this.version.assignments?.some(
          (assignment) =>
            assignment.employee_id === selected.employeeId &&
            assignment.target_date === selected.targetDate
        )
    );
    if (!selected || !hasAssignment) {
      setInlineError(
        "schedule-edit-error",
        "生成後勤務表の欠勤対象セルを選択してください。"
      );

      return;
    }
    const employeeSelect = byId<HTMLSelectElement>("absence-employee");
    if (![...employeeSelect.options].some((option) => option.value === selected.employeeId)) {
      const employee = this.options.employees().find((item) => item.id === selected.employeeId);
      employeeSelect.add(new Option(employee?.name || selected.employeeId, selected.employeeId));
    }
    employeeSelect.value = selected.employeeId;
    byId<HTMLInputElement>("absence-start").value = selected.targetDate;
    byId<HTMLInputElement>("absence-end").value = this.period?.end_date || selected.targetDate;
    byId<HTMLDialogElement>("absence-dialog").showModal();
    byId("absence-cancel").focus();
  }

  private renderAbsenceRelaxationCandidates(candidates: AbsenceRelaxationCandidate[]): void {
    this.absenceRelaxationCandidates = candidates;
    const panel = byId("absence-relaxation-panel");
    const list = byId("absence-relaxation-list");
    const button = byId<HTMLButtonElement>("absence-relaxation-submit");
    if (!candidates.length) {
      panel.classList.add("hidden");
      list.innerHTML = "";
      button.disabled = true;
      return;
    }
    panel.classList.remove("hidden");
    button.disabled = false;
    list.innerHTML = candidates
      .map((candidate, index) => {
        const shifts = candidate.member_shifts?.length
          ? ` 対象勤務: ${candidate.member_shifts.join(" / ")}`
          : "";
        const label =
          candidate.message ||
          `${candidate.target_date}の勤務グループ「${candidate.group_name}」を${candidate.current_min_count}→${candidate.min_count}に下げる`;
        return `<label class="flex gap-2 rounded border border-amber-200 bg-white px-3 py-2 text-sm">
          <input type="checkbox" class="mt-1" data-absence-relaxation-index="${index}">
          <span>${escapeHtml(label)}${escapeHtml(shifts)}</span>
        </label>`;
      })
      .join("");
  }

  private selectedAbsenceRelaxations(): StaffingGroupRelaxationSelection[] {
    return [
      ...document.querySelectorAll<HTMLInputElement>(
        "[data-absence-relaxation-index]:checked"
      )
    ]
      .map((input) => Number(input.dataset.absenceRelaxationIndex))
      .filter((index) => Number.isInteger(index) && this.absenceRelaxationCandidates[index])
      .map((index) => {
        const candidate = this.absenceRelaxationCandidates[index];
        return {
          rule_id: candidate.rule_id,
          target_date: candidate.target_date,
          min_count: candidate.min_count
        };
      });
  }

  private renderGenerationRelaxationCandidates(
    candidates: StaffingGroupRelaxationCandidate[]
  ): void {
    this.generationRelaxationCandidates = candidates;
    const panel = byId("generation-relaxation-panel");
    const list = byId("generation-relaxation-list");
    const button = byId<HTMLButtonElement>("generation-relaxation-submit");
    if (!candidates.length) {
      panel.classList.add("hidden");
      list.innerHTML = "";
      button.disabled = true;
      return;
    }
    panel.classList.remove("hidden");
    button.disabled = false;
    list.innerHTML = candidates
      .map((candidate, index) => {
        const shifts = candidate.member_shifts?.length
          ? ` 対象勤務: ${candidate.member_shifts.join(" / ")}`
          : "";
        const label =
          candidate.message ||
          `${candidate.target_date}の勤務グループ「${candidate.group_name}」を${candidate.current_min_count}→${candidate.min_count}に下げる`;
        return `<label class="flex gap-2 rounded border border-amber-200 bg-white px-3 py-2 text-sm">
          <input type="checkbox" class="mt-1" data-generation-relaxation-index="${index}">
          <span>${escapeHtml(label)}${escapeHtml(shifts)}</span>
        </label>`;
      })
      .join("");
  }

  private selectedGenerationRelaxations(): StaffingGroupRelaxationSelection[] {
    return [
      ...document.querySelectorAll<HTMLInputElement>(
        "[data-generation-relaxation-index]:checked"
      )
    ]
      .map((input) => Number(input.dataset.generationRelaxationIndex))
      .filter((index) => Number.isInteger(index) && this.generationRelaxationCandidates[index])
      .map((index) => {
        const candidate = this.generationRelaxationCandidates[index];
        return {
          rule_id: candidate.rule_id,
          target_date: candidate.target_date,
          min_count: candidate.min_count
        };
      });
  }

  private formatAbsenceError(error: unknown): string {
    if (!(error instanceof ApiRequestError)) {
      return error instanceof Error ? error.message : "\u6b20\u52e4\u3092\u767b\u9332\u3067\u304d\u307e\u305b\u3093\u3067\u3057\u305f\u3002";
    }
    const blockingRequests = Array.isArray(error.payload.blocking_requests)
      ? error.payload.blocking_requests
      : [];
    const attempts = Array.isArray(error.payload.attempts)
      ? error.payload.attempts
      : Array.isArray(error.payload.absence_attempts)
        ? error.payload.absence_attempts
        : [];
    const holidayIssues = Array.isArray(error.payload.holiday_issues)
      ? error.payload.holiday_issues
      : [];
    const appendHolidayIssue = (issue: unknown): void => {
      const item = issue as Record<string, unknown>;
      if (item.employment_type === "PART_TIME") return;
      const message = typeof item.message === "string" ? item.message : "";
      const employee = typeof item.employee_name === "string" ? item.employee_name : "";
      const kind = typeof item.kind === "string" ? item.kind : "";
      const fallback = [employee, kind].filter(Boolean).join(" ");
      const line = message || fallback;
      if (line) lines.push(`  - ${line}`);
    };
    const lines: string[] = [
      "\u6b20\u52e4\u88dc\u5145\u3092\u5b9f\u884c\u3067\u304d\u307e\u305b\u3093\u3002\u8868\u793a\u3055\u308c\u305f\u8a66\u884c\u7d50\u679c\u3092\u78ba\u8a8d\u3057\u3066\u304f\u3060\u3055\u3044\u3002"
    ];
    if (blockingRequests.length) {
      lines.push("\u5e0c\u671b\u4f11\u30fb\u6709\u4f11\u306e\u5019\u88dc:");
      blockingRequests.forEach((request) => {
        const item = request as Record<string, unknown>;
        const date = typeof item.target_date === "string" ? item.target_date : "";
        const employee = typeof item.employee_name === "string" ? item.employee_name : "";
        const label = typeof item.label === "string" ? item.label : "";
        lines.push(`  - ${date} ${employee} ${label}`.trimEnd());
      });
    }
    if (holidayIssues.length && !attempts.length) {
      lines.push("公休数の理由:");
      holidayIssues.forEach(appendHolidayIssue);
    }
    if (!attempts.length) return lines.join("\n");
    lines.push("\u8a66\u884c\u7d50\u679c:");
    attempts.forEach((attempt, index) => {
      const item = attempt as Record<string, unknown>;
      const label = typeof item.label === "string" ? item.label : `${index + 1}\u56de\u76ee`;
      const startDate = typeof item.start_date === "string" ? item.start_date : "";
      const endDate = typeof item.end_date === "string" ? item.end_date : "";
      const range = startDate && endDate ? `\uff08${startDate}\u301c${endDate}\uff09` : "";
      const status = typeof item.status === "string" ? item.status : "";
      const message = typeof item.message === "string" ? item.message : "";
      const attemptHolidayIssues = Array.isArray(item.holiday_issues)
        ? item.holiday_issues
        : [];
      lines.push(`\u30fb${label}${range}${status ? `: ${status}` : ""}`);
      if (attemptHolidayIssues.length) {
        attemptHolidayIssues.forEach(appendHolidayIssue);
      } else {
        message
          .split("/")
          .map((part) => part.trim())
          .filter(Boolean)
          .forEach((part) => {
            lines.push(`  - ${part}`);
          });
      }
    });
    return lines.join("\n");
  }

  private async submitAbsence(
    staffingGroupRelaxations: StaffingGroupRelaxationSelection[] = []
  ): Promise<void> {
    if (!this.version) return;
    const submit = byId<HTMLButtonElement>("absence-submit");
    const relaxationSubmit = byId<HTMLButtonElement>("absence-relaxation-submit");
    const cancel = byId<HTMLButtonElement>("absence-cancel");
    const status = byId("absence-status");
    const originalText = submit.textContent || "欠勤補充を実行";
    const startedAt = Date.now();
    const startDate = byId<HTMLInputElement>("absence-start").value;
    const endDate = byId<HTMLInputElement>("absence-end").value;
    if (endDate < startDate) {
      setInlineError("absence-error", "欠勤終了日は欠勤開始日以降にしてください。");
      return;
    }
    const renderElapsed = () => {
      const elapsed = Math.floor((Date.now() - startedAt) / 1000);
      status.textContent = `欠勤補充中... ${elapsed}秒経過 / 最大300秒`;
    };
    submit.disabled = true;
    relaxationSubmit.disabled = true;
    cancel.disabled = true;
    submit.setAttribute("aria-busy", "true");
    submit.textContent = "欠勤補充中...";
    setInlineError("absence-error", "");
    if (!staffingGroupRelaxations.length) {
      this.renderAbsenceRelaxationCandidates([]);
    }
    renderElapsed();
    const timer = window.setInterval(renderElapsed, 1000);
    try {
      const result = await api<{
        version: Version;
        absence_candidate_stage?: string;
        changed_employee_count?: number;
        changed_cell_count?: number;
        staffing_group_shortfalls?: StaffingGroupShortfall[];
      }>(`/api/versions/${this.version.id}/absence`, {
        method: "POST",
        body: JSON.stringify({
          employee_id: byId<HTMLSelectElement>("absence-employee").value,
          start_date: startDate,
          end_date: endDate,
          ...(staffingGroupRelaxations.length
            ? { staffing_group_relaxations: staffingGroupRelaxations }
            : {})
        })
      });
      byId<HTMLDialogElement>("absence-dialog").close();
      this.renderAbsenceRelaxationCandidates([]);
      status.textContent = "欠勤補充が完了しました。";
      showMessage("欠勤補充を新版として保存しました。");
      if (result.absence_candidate_stage || result.changed_cell_count !== undefined) {
        showMessage(
          `欠勤補充: ${result.absence_candidate_stage || "候補"} / ${
            result.changed_employee_count ?? 0
          }人・${result.changed_cell_count ?? 0}セル変更`
        );
      }
      if (result.staffing_group_shortfalls?.length) {
        const shown = result.staffing_group_shortfalls
          .slice(0, 3)
          .map(
            (item) =>
              `${item.target_date} ${item.group_name}: ${item.required_count}→${item.actual_count}`
          )
          .join(" / ");
        const suffix =
          result.staffing_group_shortfalls.length > 3
            ? ` ほか${result.staffing_group_shortfalls.length - 3}件`
            : "";
        showMessage(`勤務グループ人数を一時緩和しました: ${shown}${suffix}`);
      }
      if (this.period) {
        await this.loadPeriod(this.period.id, false, result.version.id);
      }
    } catch (error) {
      setInlineError("absence-error", this.formatAbsenceError(error));
      if (error instanceof ApiRequestError) {
        const candidates = Array.isArray(error.payload.relaxation_candidates)
          ? (error.payload.relaxation_candidates as AbsenceRelaxationCandidate[])
          : [];
        this.renderAbsenceRelaxationCandidates(candidates);
      } else {
        this.renderAbsenceRelaxationCandidates([]);
      }
      status.textContent = "欠勤補充に失敗しました。表示された試行結果を確認してください。";
    } finally {
      window.clearInterval(timer);
      submit.disabled = false;
      relaxationSubmit.disabled = !this.absenceRelaxationCandidates.length;
      cancel.disabled = false;
      submit.removeAttribute("aria-busy");
      submit.textContent = originalText;
    }
  }

  private setGenerateRunning(running: boolean): void {
    const button = byId<HTMLButtonElement>("generate-schedule");
    const relaxationButton = byId<HTMLButtonElement>("generation-relaxation-submit");
    button.disabled = running;
    button.textContent = running ? "生成中..." : "自動生成";
    relaxationButton.disabled = running || !this.generationRelaxationCandidates.length;
  }

  private renderGenerateStatus(job: GenerationJob): void {
    const phase = job.current_phase ? `第${job.current_phase}段階` : "準備中";
    const elapsed = Math.floor(job.elapsed_seconds || 0);
    const max = Math.floor(job.max_seconds || 300);
    byId("generate-status").textContent =
      `${job.message || "生成中"} ${job.progress_percent}% / ${phase} / ${elapsed}秒経過 / 最大${max}秒`;
  }

  private generationPerformanceText(job: GenerationJob): string {
    const performance = job.performance;
    if (!performance) return "";
    const modelBuild = performance.model_build_seconds || 0;
    const solver = performance.solver_seconds || 0;
    const saveValidate = performance.save_validate_seconds || 0;
    const total = Math.round(modelBuild + solver + saveValidate);
    const solverSeconds = Math.round(solver);
    const workerCount = performance.worker_count || 1;
    return ` / 生成${total}秒 / 探索${solverSeconds}秒 / ${workerCount}並列`;
  }

  private generationJobError(job: GenerationJob): string {
    const constraintMessages = (job.constraint_issues || [])
      .filter((issue) => issue.severity !== "WARNING")
      .map((issue) => issue.message)
      .filter((message): message is string => Boolean(message));
    const issueMessages = (job.precheck_issues || [])
      .map((issue) => issue.message)
      .filter((message): message is string => Boolean(message));
    const errors = job.errors || [];
    return Array.from(
      new Set([job.message, ...constraintMessages, ...issueMessages, ...errors].filter(Boolean))
    ).join("\n");
  }

  private generationBanOverrideMessage(job: GenerationJob): string {
    return (job.ban_overrides || [])
      .map((item) => item.message)
      .filter((message): message is string => Boolean(message))
      .join("\n");
  }

  private generationRelaxationMessage(job: GenerationJob): string {
    const relaxations = job.staffing_group_relaxations || [];
    if (!relaxations.length) return "";
    const shown = relaxations
      .slice(0, 3)
      .map(
        (item) =>
          `${item.target_date} ${item.group_name} ${item.original_min_count}→${item.min_count}`
      )
      .join("、");
    const suffix = relaxations.length > 3 ? ` ほか${relaxations.length - 3}件` : "";
    return `勤務グループ人数を一時緩和しました: ${shown}${suffix}`;
  }

  private persistGenerationJob(job: GenerationJob): void {
    localStorage.setItem(
      GENERATION_JOB_STORAGE_KEY,
      JSON.stringify({ job_id: job.job_id, period_id: job.period_id })
    );
    this.generationJobId = job.job_id;
  }

  private clearGenerationJob(): void {
    if (this.generationPollTimer !== null) {
      window.clearTimeout(this.generationPollTimer);
      this.generationPollTimer = null;
    }
    this.generationJobId = null;
    localStorage.removeItem(GENERATION_JOB_STORAGE_KEY);
  }

  private restoreGenerationJob(): void {
    const raw = localStorage.getItem(GENERATION_JOB_STORAGE_KEY);
    if (!raw) return;
    try {
      const parsed = JSON.parse(raw) as { job_id?: string };
      if (parsed.job_id) {
        this.setGenerateRunning(true);
        void this.pollGenerationJob(parsed.job_id);
      }
    } catch {
      localStorage.removeItem(GENERATION_JOB_STORAGE_KEY);
    }
  }

  private scheduleGenerationPoll(jobId: string): void {
    if (this.generationPollTimer !== null) {
      window.clearTimeout(this.generationPollTimer);
    }
    this.generationPollTimer = window.setTimeout(() => {
      void this.pollGenerationJob(jobId);
    }, this.initialVersionId ? 1000 : 300);
  }

  private async pollGenerationJob(jobId: string): Promise<void> {
    this.generationJobId = jobId;
    try {
      const job = await api<GenerationJob & {improvement_available?: boolean; changed_cells?: number}>(`/api/generation-jobs/${jobId}`);
      if (this.generationJobId !== jobId) return;
      if (job.version && this.initialVersionId !== job.version.id) {
        if (hasDirtyDrafts() || (this.period && this.period.id !== job.period_id)) {
          this.invalidateSearches();
          return;
        }
        this.initialVersionId = job.version.id;
        window.dispatchEvent(new Event("shiftplanner:version-saved"));
        await this.loadPeriod(job.period_id, false, job.version.id);
        if (this.generationJobId !== jobId) return;
      }
      this.renderGenerateStatus(job);
      if (job.status === "queued" || job.status === "running") {
        if (job.version) byId("generate-status").textContent =
          `成立版を保存しました。品質改善中 ${job.progress_percent}% / ${job.elapsed_seconds}秒経過`;
        this.setGenerateRunning(true);
        this.scheduleGenerationPoll(jobId);
        return;
      }
      this.clearGenerationJob();
      this.setGenerateRunning(false);
      if (job.status === "succeeded" && job.version) {
        if (this.version?.id === job.version.id && job.staffing_warnings?.length) {
          this.version.staffing_warnings = job.staffing_warnings;
          this.renderWarnings();
        }
        const relaxationMessage = this.generationRelaxationMessage(job);
        const banOverrideMessage = this.generationBanOverrideMessage(job);
        showMessage(
          [relaxationMessage || "シフトを生成しました。", banOverrideMessage]
            .filter(Boolean)
            .join("\n")
        );
        setInlineError("schedule-action-error", "");
        if (job.improvement_available && this.version?.id === job.version.id) {
          this.improvementId = jobId;
          const button = byId("adopt-improvement");
          button.classList.remove("hidden");
          button.textContent = `改善版を新版として保存（変更${job.changed_cells}セル）`;
        }
        byId("generate-status").textContent =
          `生成完了 100%${this.generationPerformanceText(job)}` +
          (this.improvementId ? "　改善版が見つかりました。採用すると別の版に保存します。" : "");
        this.renderGenerationRelaxationCandidates([]);
        return;
      }
      setInlineError(
        "schedule-action-error",
        this.generationJobError(job) || "生成できませんでした。"
      );
      const failure = job as GenerationJob & {timed_out?: boolean; solver_status?: string};
      const timedOut = failure.timed_out || /timeout|時間切れ|制限時間|タイムアウト|時間内に/i.test(
        [failure.solver_status, this.generationJobError(job)].join(" ")
      ) || (job.max_seconds > 0 && job.elapsed_seconds >= job.max_seconds);
      if (job.status === "failed" && !timedOut && this.period?.id === job.period_id) void this.diagnoseStructured();
    } catch (error) {
      if (this.generationJobId !== jobId) return;
      this.clearGenerationJob();
      this.setGenerateRunning(false);
      const message =
        error instanceof Error
          ? error.message
          : "生成状態を再取得できません。再実行してください。";
      byId("generate-status").textContent = message;
      setInlineError("schedule-action-error", message);
    }
  }

  private async generate(
    staffingGroupRelaxations: StaffingGroupRelaxationSelection[] = []
  ): Promise<void> {
    setInlineError("schedule-action-error", "");
    if (!this.period) {
      showMessage("対象期間を選択してください。", "error");
      return;
    }
    if (hasDirtyDrafts() || this.requestGrid?.dirty || this.scheduleGrid?.dirty) {
      setInlineError("schedule-action-error", "先に未保存の変更を保存してください。");
      return;
    }
    this.invalidateSearches();
    const epoch = this.diagnosticEpoch;
    this.clearGenerationJob();
    this.setGenerateRunning(true);
    byId("generate-status").textContent = "生成ジョブを開始しています...";
    try {
      if (!staffingGroupRelaxations.length) {
        this.renderGenerationRelaxationCandidates([]);
      }
      const job = await api<GenerationJob>(
        `/api/periods/${this.period.id}/generate-jobs`,
        {
          method: "POST",
          body: JSON.stringify(
            staffingGroupRelaxations.length
              ? { staffing_group_relaxations: staffingGroupRelaxations }
              : {}
          )
        }
      );
      if (epoch !== this.diagnosticEpoch || hasDirtyDrafts()) {
        await api(`/api/generation-jobs/${job.job_id}/stop`, {method:"POST"});
        this.setGenerateRunning(false);
        byId("generate-status").textContent = "変更があったため生成を停止しました。";
        return;
      }
      this.persistGenerationJob(job);
      this.renderGenerateStatus(job);
      await this.pollGenerationJob(job.job_id);
    } catch (error) {
      this.clearGenerationJob();
      setInlineError(
        "schedule-action-error",
        error instanceof Error ? error.message : "生成できませんでした。"
      );
      this.setGenerateRunning(false);
    }
  }

  private async diagnose(): Promise<void> {
    if (!this.period) return;
    const button = byId<HTMLButtonElement>("diagnose-schedule");
    const status = byId("diagnose-status");
    const originalText = button.textContent || "生成不能を診断";
    const startedAt = Date.now();
    const renderElapsed = () => {
      const elapsed = Math.floor((Date.now() - startedAt) / 1000);
      status.textContent = `診断中... ${elapsed}秒経過 / 最大300秒`;
    };
    button.disabled = true;
    button.textContent = "診断中...";
    renderElapsed();
    const timer = window.setInterval(renderElapsed, 1000);
    try {
      const result = await api<{
        message?: string;
        elapsed_seconds?: number;
        timed_out?: boolean;
        precheck_issues?: Array<{ message: string; suggestion?: string }>;
        warnings?: Array<{ message: string }>;
        suggestions: Array<{
          message: string;
          changes: Array<{
            employee_name: string;
            target_date: string;
            from: string;
            to: string;
          }>;
        }>;
      }>(`/api/periods/${this.period.id}/diagnose`, { method: "POST" });
      const issueHtml = (result.precheck_issues || []).length
        ? `<div class="mb-3 rounded-md border border-red-200 bg-red-50 p-3">
            <strong>事前検証で見つかった問題</strong>
            <ul class="mt-2 list-disc pl-5">${(result.precheck_issues || [])
              .map(
                (issue) =>
                  `<li>${escapeHtml(issue.message)}${
                    issue.suggestion ? ` ${escapeHtml(issue.suggestion)}` : ""
                  }</li>`
              )
              .join("")}</ul>
          </div>`
        : "";
      const warningHtml = (result.warnings || []).length
        ? `<div class="mb-3 rounded-md border border-amber-200 bg-amber-50 p-3">
            <strong>警告</strong>
            <ul class="mt-2 list-disc pl-5">${(result.warnings || [])
              .map((warning) => `<li>${escapeHtml(warning.message)}</li>`)
              .join("")}</ul>
          </div>`
        : "";
      const suggestionHtml = result.suggestions.length
        ? `<ol class="space-y-3">${result.suggestions
            .map(
              (suggestion) => `<li class="rounded-md border border-blue-200 bg-blue-50 p-3">
                <strong>${escapeHtml(suggestion.message)}</strong>
                <ul class="mt-2 list-disc pl-5">${suggestion.changes
                  .map((change) => {
                    const datePrefix = change.target_date
                      ? `${escapeHtml(change.target_date)}: `
                      : "";
                    return `<li>${escapeHtml(change.employee_name)} ${datePrefix}${escapeHtml(
                      change.from
                    )} → ${escapeHtml(change.to)}</li>`;
                  })
                  .join("")}</ul>
              </li>`
            )
            .join("")}</ol>`
        : "";
      byId("warning-list").innerHTML =
        issueHtml ||
        warningHtml ||
        suggestionHtml
          ? `${issueHtml}${warningHtml}${suggestionHtml}`
          : `<p>${escapeHtml(
              result.message || "時間内に検証済み候補を発見できませんでした。設定条件を見直してください。"
            )}</p>`;
      status.textContent = `診断完了: ${result.elapsed_seconds ?? Math.round(
        (Date.now() - startedAt) / 1000
      )}秒`;
    } catch (error) {
      showMessage(error instanceof Error ? error.message : "診断できませんでした。", "error");
      status.textContent = "診断に失敗しました。";
    } finally {
      window.clearInterval(timer);
      button.disabled = false;
      button.textContent = originalText;
    }
  }

  private async diagnoseStructured(): Promise<void> {
    if (!this.period) return;
    if (hasDirtyDrafts() || this.generationJobId) {
      showMessage("未保存の変更を保存し、生成が終了してから診断してください。", "error");
      return;
    }
    this.showResults();
    this.invalidateDiagnosis();
    const epoch = this.diagnosticEpoch;
    this.renderGenerationRelaxationCandidates([]);
    const button = byId<HTMLButtonElement>("diagnose-schedule");
    const status = byId("diagnose-status");
    const originalText = button.textContent || "生成不能を診断";
    const startedAt = Date.now();
    let stage = "診断を開始しています";
    const list = byId("warning-list");
    list.replaceChildren();
    this.repairs = [];
    const renderElapsed = () => {
      if (epoch !== this.diagnosticEpoch) return;
      const elapsed = Math.floor((Date.now() - startedAt) / 1000);
      status.textContent = `診断中・${stage}　${elapsed}秒経過 / 最大300秒`;
    };
    button.disabled = true;
    button.textContent = "診断中...";
    renderElapsed();
    const timer = window.setInterval(renderElapsed, 1000);
    try {
      const {job_id} = await api<{job_id: string}>(`/api/periods/${this.period.id}/diagnostic-jobs`, {method:"POST"});
      if (epoch !== this.diagnosticEpoch || hasDirtyDrafts()) {
        await api(`/api/diagnostic-jobs/${job_id}`, {method:"DELETE"});
        return;
      }
      this.diagnosticId = job_id;
      let previous = "";
      while (epoch === this.diagnosticEpoch) {
        const result = await api<{
          done?: boolean;
          stage?: string;
          finding?: string;
          error?: string;
          message?: string;
          elapsed_seconds?: number;
          timed_out?: boolean;
          precheck_issues?: Array<{ message: string; suggestion?: string }>;
          warnings?: Array<{ message: string }>;
          diagnostic_issues?: Array<SimultaneousStaffingIssue & {
            title?: string;
            message?: string;
            category?: string;
            confidence?: string;
            suggestion?: string;
            group_name?: string;
            target_date?: string;
            required_count?: number;
            fixed_count?: number;
            candidate_count?: number;
            member_shifts?: string[];
            excluded_reasons?: Array<{ reason: string; count: number }>;
            employee_name?: string;
            replacement_count?: number;
            replacement_dates?: Array<{
              target_date: string;
              default_shift_symbol: string;
              replacement_shift_symbol: string;
              request_label: string;
            }>;
            request_conflicts?: Array<{
              employee_id: string;
              employee_name: string;
              target_date: string;
              request_type: string;
              shift_type_id: string | null;
              shift_symbol: string;
            }>;
          }>;
          recommendations?: Array<{ title?: string; message?: string }>;
          relaxation_candidates?: StaffingGroupRelaxationCandidate[];
          checked_constraints?: Array<{
            type?: string;
            status?: string;
            changes?: Array<{ employee_name: string; before: number; after: number }>;
            message?: string;
            member_shifts?: string[];
          }>;
          suggestions?: Array<{
            verified?: boolean;
            message: string;
            reason?: string;
            impact?: string;
            resolved_issue_codes?: string[];
            changes: Array<{
              employee_name: string;
              target_date: string;
              from: string;
              to: string;
            }>;
          }>;
          repair_options?: Array<{
            verified: boolean;
            message: string;
            reason: string;
            impact: string;
            resolved_issue_codes: string[];
            changes: Array<{
              employee_id?: string;
              to_request_type?: string | null;
              employee_name: string;
              target_date: string;
              from: string;
              to: string;
            }>;
          }>;
          diagnostic_stats?: {
            requests_considered?: number;
            alternatives_considered?: number;
            single_probes?: number;
            combination_probes?: number;
          };
        }>(`/api/diagnostic-jobs/${job_id}`);
        if (epoch !== this.diagnosticEpoch) return;
        if (result.error) throw new Error(result.error);
        if (result.stage) {
          stage = result.stage;
          renderElapsed();
        }
        const state = JSON.stringify(result, (key, value) => key === "stage" ? undefined : value);
        if (!result.done && previous === state) {
          await new Promise(resolve => window.setTimeout(resolve, 500));
          continue;
        }
        previous = state;
        const candidates = result.relaxation_candidates || [];
        if (JSON.stringify(candidates) !== JSON.stringify(this.generationRelaxationCandidates)) {
          const selected = this.selectedGenerationRelaxations();
          this.renderGenerationRelaxationCandidates(candidates);
          candidates.forEach((candidate, index) => {
            if (selected.some(item => item.rule_id === candidate.rule_id && item.target_date === candidate.target_date)) {
              const input = document.querySelector<HTMLInputElement>(`[data-generation-relaxation-index="${index}"]`);
              if (input) input.checked = true;
            }
          });
        }

        const findingHtml = result.finding
          ? `<p role="status" class="mb-3 rounded-md border border-blue-200 bg-blue-50 p-3">${escapeHtml(result.finding)}</p>`
          : "";
        const diagnosticHtml = (result.diagnostic_issues || []).length
          ? `<div class="mb-3 space-y-3">${(result.diagnostic_issues || [])
              .map((issue) => {
                const meta = [
                  issue.category,
                  issue.confidence ? `信頼度: ${issue.confidence}` : "",
                  issue.target_date,
                  issue.group_name
                ].filter(Boolean);
                const details = issue.shift_requirements?.length ? [] : [
                  issue.required_count !== undefined ? `必要: ${issue.required_count}名` : "",
                  issue.fixed_count !== undefined ? `固定済み: ${issue.fixed_count}名` : "",
                  issue.candidate_count !== undefined ? `候補: ${issue.candidate_count}名` : "",
                  issue.member_shifts?.length ? `対象勤務: ${issue.member_shifts.join(" / ")}` : ""
                ].filter(Boolean);
                const reasons = issue.excluded_reasons?.length
                  ? `<ul class="mt-2 list-disc pl-5">${issue.excluded_reasons
                      .map(
                        (reason) =>
                          `<li>${escapeHtml(reason.reason)}: ${escapeHtml(String(reason.count))}名</li>`
                      )
                      .join("")}</ul>`
                  : "";
                const replacementDates = issue.replacement_dates?.length
                  ? `<ul class="mt-2 list-disc pl-5">${issue.replacement_dates
                      .map(
                        (item) =>
                          `<li>${escapeHtml(item.target_date)}: ${escapeHtml(
                            item.default_shift_symbol
                          )}既定を${escapeHtml(item.request_label)}で上書き → ${escapeHtml(
                            item.replacement_shift_symbol
                          )} 1名必要</li>`
                      )
                      .join("")}</ul>`
                  : "";
                const requestConflicts = issue.request_conflicts?.length
                  ? `<div class="mt-2 max-h-72 overflow-y-auto rounded border border-red-200 bg-white p-2">
                      <strong class="text-sm">競合する勤務希望</strong>
                      <ul class="mt-1 space-y-1 text-sm">${issue.request_conflicts
                        .map(
                          (item) =>
                            `<li>${escapeHtml(item.target_date)} ${escapeHtml(
                              item.employee_name
                            )} ${escapeHtml(item.shift_symbol)}</li>`
                        )
                        .join("")}</ul>
                    </div>`
                  : "";
                return `<section class="rounded-md border border-red-200 bg-red-50 p-3">
                  <div class="text-xs font-semibold text-red-700">${escapeHtml(meta.join(" / "))}</div>
                  <strong class="mt-1 block">${escapeHtml(issue.title || "生成不能の原因候補")}</strong>
                  <p class="mt-1">${escapeHtml(issue.message || "")}</p>
                  ${issue.suggestion ? `<p class="mt-2 text-sm">対処: ${escapeHtml(issue.suggestion)}</p>` : ""}
                  ${details.length ? `<p class="mt-2 text-sm">${escapeHtml(details.join("、"))}</p>` : ""}
                  ${reasons}
                  ${replacementDates}
                  ${requestConflicts}
                  ${renderSimultaneousStaffingDetails(issue)}
                </section>`;
              })
              .join("")}</div>`
          : "";
        const issueHtml = !diagnosticHtml && (result.precheck_issues || []).length
          ? `<div class="mb-3 rounded-md border border-red-200 bg-red-50 p-3">
              <strong>事前検証で見つかった問題</strong>
              <ul class="mt-2 list-disc pl-5">${(result.precheck_issues || [])
                .map(
                  (issue) =>
                    `<li>${escapeHtml(issue.message)}${
                      issue.suggestion ? ` ${escapeHtml(issue.suggestion)}` : ""
                    }</li>`
                )
                .join("")}</ul>
            </div>`
          : "";
        const warningHtml = (result.warnings || []).length
          ? `<div class="mb-3 rounded-md border border-amber-200 bg-amber-50 p-3">
              <strong>警告</strong>
              <ul class="mt-2 list-disc pl-5">${(result.warnings || [])
                .map((warning) => `<li>${escapeHtml(warning.message)}</li>`)
                .join("")}</ul>
            </div>`
          : "";
        const summaryHtml = !diagnosticHtml && !issueHtml && result.message
          ? `<div class="mb-3 rounded-md border ${
              result.timed_out
                ? "border-amber-200 bg-amber-50"
                : "border-slate-200 bg-white"
            } p-3"><strong>${result.timed_out ? "診断時間切れ" : "診断結果"}</strong><p class="mt-1">${escapeHtml(
              result.message
            )}</p></div>`
          : result.timed_out && (diagnosticHtml || issueHtml)
            ? '<p class="mb-3 rounded-md border border-amber-200 bg-amber-50 p-3">追加の診断は時間切れです。上記の検出済みの原因は確認できています。</p>'
            : "";
        const recommendationHtml = (result.recommendations || []).length
          ? `<div class="mb-3 rounded-md border border-blue-200 bg-blue-50 p-3">
              <strong>変更案</strong>
              <ul class="mt-2 list-disc pl-5">${(result.recommendations || [])
                .map(
                  (item) =>
                    `<li><strong>${escapeHtml(item.title || "変更案")}</strong>: ${escapeHtml(
                      item.message || ""
                    )}</li>`
                )
                .join("")}</ul>
            </div>`
          : "";
        const nightCheck = result.checked_constraints?.find(item => item.type === "NIGHT_LIMIT_CHECK");
        const nightHtml = nightCheck
          ? `<section class="mb-3 rounded-md border p-3 ${
              nightCheck.status === "VERIFIED" ? "border-emerald-200 bg-emerald-50" : "border-slate-200 bg-white"
            }">
              <strong>夜勤上限の試算${nightCheck.status === "VERIFIED" ? "（生成・検証済みの一例）" : ""}</strong>
              <p class="mt-1">${escapeHtml(nightCheck.message || "")}</p>
              ${nightCheck.changes?.length ? `<ul class="mt-2 list-disc pl-5">${nightCheck.changes.map(
                row => `<li>${escapeHtml(row.employee_name)}　${row.before}回 → ${row.after}回（＋${row.after - row.before}回）</li>`
              ).join("")}</ul>` : ""}
            </section>`
          : "";
        const otherChecks = result.checked_constraints?.filter(item => item.type !== "NIGHT_LIMIT_CHECK") || [];
        const checkedHtml = otherChecks.length
          ? `<details class="mb-3 rounded-md border border-slate-200 bg-white p-3">
              <summary class="cursor-pointer font-semibold">確認した条件</summary>
              <ul class="mt-2 list-disc pl-5">${otherChecks
                .map((item) => {
                  const details = [
                    item.message || "",
                    item.member_shifts?.length ? `対象勤務: ${item.member_shifts.join(" / ")}` : ""
                  ].filter(Boolean);
                  return `<li>${escapeHtml(details.join("、"))}</li>`;
                })
                .join("")}</ul>
            </details>`
          : "";
        const repairOptions = result.repair_options?.length
          ? result.repair_options.filter((option) => option.verified)
          : [];
        const suggestionHtml = repairOptions.length
          ? `<div class="mb-3 rounded-md border border-emerald-200 bg-emerald-50 p-3">
              <strong>検証済み修正案</strong>
              <p class="mt-1 text-sm">以下は診断用生成で、全条件を満たすことを実際に確認した案です。勤務希望は自動変更されません。</p>
              <ol class="mt-3 space-y-3">${repairOptions
              .map(
                (suggestion) => `<li class="rounded-md border border-emerald-200 bg-white p-3">
                  <strong>${escapeHtml(suggestion.message)}</strong> <strong data-repair></strong>
                  <ul class="mt-2 list-disc pl-5">${suggestion.changes
                    .map((change) => {
                      const datePrefix = change.target_date
                        ? `${escapeHtml(change.target_date)}: `
                        : "";
                      return `<li>${escapeHtml(change.employee_name)} ${datePrefix}${escapeHtml(
                        change.from
                      )} → ${escapeHtml(change.to)}</li>`;
                    })
                    .join("")}</ul>
                  ${suggestion.reason ? `<p class="mt-2 text-sm">根拠: ${escapeHtml(suggestion.reason)}</p>` : ""}
                  ${suggestion.impact ? `<p class="mt-1 text-sm">影響: ${escapeHtml(suggestion.impact)}</p>` : ""}
                </li>`
              )
              .join("")}</ol>
            </div>`
          : "";
        byId("diagnosis-stale").hidden = true;
        const detailsOpen = list.querySelector("details")?.open;
        const html = findingHtml + nightHtml + diagnosticHtml + issueHtml + summaryHtml +
          suggestionHtml + warningHtml + recommendationHtml + checkedHtml;
        list.innerHTML = html || (result.done ? `<p>${escapeHtml(
          result.message || "時間内に検証済みの候補を発見できませんでした。設定条件を確認してください。"
        )}</p>` : "");
        const details = list.querySelector("details");
        if (detailsOpen && details) details.open = true;
        this.repairs = repairOptions.map(option => option.changes);
        this.refreshRepairs();
        if (!result.done) {
          if (repairOptions.length) button.textContent = "追加案を探索中...";
          await new Promise(resolve => window.setTimeout(resolve, 500));
          continue;
        }
        status.textContent = `診断完了 ${result.elapsed_seconds ?? Math.round(
          (Date.now() - startedAt) / 1000
        )}秒` + (result.diagnostic_stats
          ? ` / 単独変更${result.diagnostic_stats.single_probes || 0}通り・組み合わせ${result.diagnostic_stats.combination_probes || 0}通りを確認`
          : "");
        break;
      }
    } catch (error) {
      if (epoch !== this.diagnosticEpoch) return;
      this.renderGenerationRelaxationCandidates([]);
      showMessage(error instanceof Error ? error.message : "診断できませんでした。", "error");
      status.textContent = "診断に失敗しました。";
    } finally {
      window.clearInterval(timer);
      button.disabled = false;
      button.textContent = originalText;
    }
  }

  public selectWorkspace(mode: "request" | "schedule"): void {
    this.showGrid(mode === "schedule");
  }

  private bindActions(): void {
    for (const mode of ["request", "schedule"] as const) {
      const button = byId("show-" + mode);
      button.onclick = async () => {
        if (button.getAttribute("aria-pressed") === "true" || this.saving) return;
        if (await confirmDiscardDrafts()) this.selectWorkspace(mode);
      };
    }
    byId("toggle-results").onclick = () => {
      this.showResults();
      const panel = byId("schedule-results");
      panel.focus({ preventScroll: true });
      panel.scrollIntoView({ block: "start" });
    };
    byId("close-results").onclick = () => {
      this.showResults(false);
      byId("toggle-results").focus();
    };
    byId("recheck-version").onclick = () => void this.review(false);
    byId("export-version").onclick = event => {
      event.preventDefault();
      void this.review(true);
    };
    byId("request-grid").addEventListener("input", (event) => {
      const input = event.target;
      if (!(input instanceof HTMLInputElement)) return;
      const targetDate = input.dataset.externalLeaderDate;
      if (!targetDate) return;
      this.externalNightLeaderDraft.set(targetDate, input.value);
      notifyDirtyProvidersChanged();
    });
    byId<HTMLFormElement>("period-form").addEventListener("submit", (event) => {
      event.preventDefault();
      void (async () => {
        const period = await api<Period>("/api/periods", {
          method: "POST",
          body: JSON.stringify({
            year: Number(byId<HTMLInputElement>("period-year").value),
            month: Number(byId<HTMLSelectElement>("period-month").value),
            default_holiday_target_units: Math.round(
              Number(byId<HTMLInputElement>("period-default-holiday").value) * 2
            ),
            default_max_consecutive_days: 5
          })
        });
        await this.options.onPeriodCreated(period);
        this.renderPeriodOptions();
        byId<HTMLSelectElement>("period-select").value = period.id;
        await this.loadPeriod(period.id);
      })().catch((error) =>
        setInlineError(
          "schedule-action-error",
          error instanceof Error ? error.message : "対象期間を追加できませんでした。"
        )
      );
    });
    byId<HTMLSelectElement>("period-select").addEventListener("change", (event) => {
      const select = event.currentTarget as HTMLSelectElement;
      const previous = this.period?.id || "";
      const target = select.value;
      void (async () => {
        if (!(await confirmDiscardDrafts())) {
          select.value = previous;
          return;
        }
        select.value = target;
        await this.loadPeriod(target);
      })();
    });
    byId("delete-period").addEventListener("click", () => {
      void this.openDeletePeriodDialog();
    });
    byId<HTMLSelectElement>("version-select").addEventListener("change", (event) => {
      const select = event.currentTarget as HTMLSelectElement;
      const previous = this.version?.id || "";
      const target = select.value;
      void (async () => {
        if (!(await confirmDiscardDrafts())) {
          select.value = previous;
          return;
        }
        select.value = target;
        await this.loadVersion(target);
      })();
    });
    byId("request-fill").addEventListener("click", () => {
      const cell = this.requestFillCell(
        byId<HTMLSelectElement>("request-fill-shift").value
      );
      this.requestGrid?.setSelectionValue(
        cell.value,
        cell.display,
        cell.className,
        cell,
        { clearSelectionAfterApply: true }
      );
    });
    byId("request-range-mode").addEventListener("click", () =>
      this.setRequestSelectionMode(!this.requestSelectionMode)
    );
    byId("request-clear").addEventListener("click", () =>
      this.requestGrid?.setSelectionValue("", "")
    );
    byId("request-undo").addEventListener("click", () => this.requestGrid?.undo());
    byId("request-redo").addEventListener("click", () => this.requestGrid?.redo());
    byId("save-requests").onclick = () => void this.savePending();
    byId("schedule-fill").addEventListener("click", () => {
      const shift = this.options
        .shifts()
        .find(
          (item) => item.id === byId<HTMLSelectElement>("schedule-fill-shift").value
        );
      if (!shift) return;
      const cell = shiftCell(
        shift,
        byId<HTMLInputElement>("schedule-fixed").checked
      );
      this.scheduleGrid?.setSelectionValue(
        cell.value,
        cell.display,
        cell.className,
        cell
      );
    });
    byId("schedule-undo").addEventListener("click", () => this.scheduleGrid?.undo());
    byId("schedule-redo").addEventListener("click", () => this.scheduleGrid?.redo());
    byId("save-schedule-edits").onclick = () => void this.savePending();
    byId("generate-schedule").addEventListener("click", () => void this.generate());
    byId("diagnose-schedule").addEventListener("click", () => void this.diagnoseStructured());
    byId("generation-relaxation-submit").addEventListener("click", () => {
      const relaxations = this.selectedGenerationRelaxations();
      if (!relaxations.length) {
        setInlineError("schedule-action-error", "緩和候補を選択してください。");
        return;
      }
      void this.generate(relaxations);
    });
    byId("finalize-version").addEventListener("click", () => {
      if (!this.version) return;
      void api(`/api/versions/${this.version.id}/finalize`, { method: "POST" })
        .then(() => {
          showMessage("この版を確定しました。");
          if (this.period) return this.loadPeriod(this.period.id, false);
        })
        .catch((error) =>
          setInlineError(
            "schedule-action-error",
            error instanceof Error ? error.message : "確定できませんでした。"
          )
        );
    });
    this.bindDialogs();
  }

  private bindDialogs(): void {
    const deleteDialog = byId<HTMLDialogElement>("delete-period-dialog");
    const deleteInput = byId<HTMLInputElement>("delete-period-confirmation");
    const deleteConfirm = byId<HTMLButtonElement>("delete-period-confirm");
    const validateDeleteConfirmation = () => {
      const expected = this.period?.start_date.slice(0, 7) || "";
      const matches = Boolean(expected) && deleteInput.value.trim() === expected;
      deleteConfirm.disabled = !matches;
      deleteInput.setAttribute(
        "aria-invalid",
        String(deleteInput.value.length > 0 && !matches)
      );
    };
    deleteInput.addEventListener("input", validateDeleteConfirmation);
    byId("delete-period-cancel").addEventListener("click", () => {
      deleteDialog.close();
      byId<HTMLButtonElement>("delete-period").focus();
    });
    deleteDialog.addEventListener("cancel", () => {
      byId<HTMLButtonElement>("delete-period").focus();
    });
    byId<HTMLFormElement>("delete-period-form").addEventListener("submit", (event) => {
      event.preventDefault();
      if (!this.period || deleteConfirm.disabled) return;
      const periodId = this.period.id;
      deleteConfirm.disabled = true;
      deleteConfirm.setAttribute("aria-busy", "true");
      deleteConfirm.textContent = "削除中...";
      setInlineError("delete-period-error", "");
      void api<{ deleted_id: string; backup_name: string }>(
        `/api/periods/${periodId}`,
        {
          method: "DELETE",
          body: JSON.stringify({ confirmation: deleteInput.value.trim() })
        }
      )
        .then(async (result) => {
          deleteDialog.close();
          await this.loadPeriod("", false);
          writeUrlState(
            { periodId: undefined, versionId: undefined },
            "replace"
          );
          await this.options.onPeriodDeleted(periodId);
          showMessage(
            `対象期間を削除しました。削除前バックアップ: ${result.backup_name}`
          );
          byId<HTMLSelectElement>("period-select").focus();
        })
        .catch((error) => {
          setInlineError(
            "delete-period-error",
            error instanceof Error ? error.message : "対象期間を削除できませんでした。"
          );
          deleteInput.setAttribute("aria-invalid", "true");
        })
        .finally(() => {
          deleteConfirm.removeAttribute("aria-busy");
          deleteConfirm.textContent = "完全削除する";
          validateDeleteConfirmation();
        });
    });
    byId("open-absence").addEventListener("click", () => {
      this.openAbsenceDialog();
    });
    byId("absence-cancel").addEventListener("click", () =>
      byId<HTMLDialogElement>("absence-dialog").close()
    );
    byId<HTMLFormElement>("absence-form").addEventListener("submit", (event) => {
      event.preventDefault();
      void this.submitAbsence();
    });
    byId("absence-relaxation-submit").addEventListener("click", () => {
      const relaxations = this.selectedAbsenceRelaxations();
      if (!relaxations.length) {
        setInlineError("absence-error", "緩和候補を選択してください。");
        return;
      }
      void this.submitAbsence(relaxations);
    });
    byId("open-local-regenerate").addEventListener("click", () => {
      if (!this.version) return;
      byId<HTMLDialogElement>("local-regenerate-dialog").showModal();
      byId("local-cancel").focus();
    });
    byId("local-cancel").addEventListener("click", () =>
      byId<HTMLDialogElement>("local-regenerate-dialog").close()
    );
    byId<HTMLFormElement>("local-regenerate-form").addEventListener("submit", (event) => {
      event.preventDefault();
      if (!this.version) return;
      const employeeId = byId<HTMLSelectElement>("local-employee").value;
      void api<{ version: Version }>(
        `/api/versions/${this.version.id}/local-regenerate`,
        {
          method: "POST",
          body: JSON.stringify({
            start_date: byId<HTMLInputElement>("local-start").value,
            end_date: byId<HTMLInputElement>("local-end").value,
            employee_ids: employeeId ? [employeeId] : [],
            fixed_assignment_ids: []
          })
        }
      )
        .then(async (result) => {
          byId<HTMLDialogElement>("local-regenerate-dialog").close();
          showMessage("局所再生成を新版として保存しました。");
          if (this.period) {
            await this.loadPeriod(this.period.id, false, result.version.id);
          }
        })
        .catch((error) =>
          setInlineError(
            "local-error",
            error instanceof Error ? error.message : "局所再生成できませんでした。"
          )
        );
    });
  }

  private async openDeletePeriodDialog(): Promise<void> {
    if (!this.period || !(await confirmDiscardDrafts())) return;
    const dialog = byId<HTMLDialogElement>("delete-period-dialog");
    const expected = this.period.start_date.slice(0, 7);
    const finalVersions = this.period.versions.filter(
      (version) => version.status === "FINAL"
    ).length;
    byId("delete-period-range").textContent =
      `${this.period.start_date} ～ ${this.period.end_date}`;
    byId("delete-period-requests").textContent =
      `${this.period.requests.length}件`;
    byId("delete-period-versions").textContent =
      `${this.period.versions.length}件`;
    byId("delete-period-final-versions").textContent =
      `${finalVersions}件`;
    byId("delete-period-expected").textContent = expected;
    const input = byId<HTMLInputElement>("delete-period-confirmation");
    input.value = "";
    input.setAttribute("aria-invalid", "false");
    byId<HTMLButtonElement>("delete-period-confirm").disabled = true;
    setInlineError("delete-period-error", "");
    dialog.showModal();
    byId("delete-period-cancel").focus();
  }
}
