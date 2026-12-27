import type {
  Employee,
  EmployeeSettingSummary,
  Period,
  PeriodDetail,
  ShiftType,
  StaffingGroupRule,
  Version
} from "./types";

export type ViewName =
  | "dashboard"
  | "schedule"
  | "employees"
  | "shifts"
  | "staffing"
  | "operations";

export const state: {
  employees: Employee[];
  employeeSettingSummaries: EmployeeSettingSummary[];
  shifts: ShiftType[];
  periods: Period[];
  staffingGroupRules: StaffingGroupRule[];
  period: PeriodDetail | null;
  employeePeriod: PeriodDetail | null;
  version: Version | null;
  view: ViewName;
} = {
  employees: [],
  employeeSettingSummaries: [],
  shifts: [],
  periods: [],
  staffingGroupRules: [],
  period: null,
  employeePeriod: null,
  version: null,
  view: "dashboard"
};

const storageKey = "shift-planner-ui-state-v2";

export type PersistedUiState = {
  view?: ViewName;
  periodId?: string;
  versionId?: string;
  employeePeriodId?: string;
  filters?: Record<string, string>;
  sidebarCollapsed?: boolean;
};

export function loadPersistedUi(): PersistedUiState {
  try {
    return JSON.parse(localStorage.getItem(storageKey) || "{}") as PersistedUiState;
  } catch {
    return {};
  }
}

export function persistUi(patch: Partial<PersistedUiState>): PersistedUiState {
  const current = loadPersistedUi();
  const next = {
    ...current,
    ...patch,
    filters: patch.filters ? { ...current.filters, ...patch.filters } : current.filters
  };
  localStorage.setItem(storageKey, JSON.stringify(next));
  return next;
}

export function readUrlState(): Partial<PersistedUiState> {
  const params = new URLSearchParams(window.location.search);
  return {
    view: (params.get("view") as ViewName | null) || undefined,
    periodId: params.get("period") || undefined,
    versionId: params.get("version") || undefined
  };
}

export function writeUrlState(
  patch: Partial<PersistedUiState>,
  mode: "push" | "replace" = "push"
): void {
  const urlState = readUrlState();
  const current = {
    ...loadPersistedUi(),
    ...(urlState.periodId ? {periodId: urlState.periodId, versionId: urlState.versionId} : {}),
    view: urlState.view || state.view,
    ...patch
  };
  const params = new URLSearchParams();
  if (current.view && current.view !== "dashboard") params.set("view", current.view);
  if (current.periodId) params.set("period", current.periodId);
  if (current.versionId) params.set("version", current.versionId);
  const url = `${window.location.pathname}${params.size ? `?${params}` : ""}`;
  window.history[mode === "push" ? "pushState" : "replaceState"](current, "", url);
  persistUi(current);
}
