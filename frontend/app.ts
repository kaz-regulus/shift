import { api } from "./core/api";
import { byId, showMessage } from "./core/dom";
import { dirtyDraftCount } from "./core/draft";
import { initializeNavigation, setDraftSaver } from "./core/navigation";
import { loadPersistedUi, state, type PersistedUiState } from "./core/state";
import type {
  Employee,
  EmployeeSettingSummary,
  Period,
  ShiftType,
  StaffingGroupRule
} from "./core/types";
import { EmployeeFeature } from "./features/employees";
import { initializeDashboard } from "./features/dashboard";
import { OperationsFeature } from "./features/operations";
import { Maintenance, browserActivity } from "./features/maintenance";
import { ScheduleFeature } from "./features/schedule";
import { ShiftFeature } from "./features/shifts";
import { StaffingFeature } from "./features/staffing";
import { initializeExceptions } from "./features/staffing-exceptions";

type Bootstrap = {
  employees: Employee[];
  shift_types: ShiftType[];
  periods: Period[];
};

let employeesFeature: EmployeeFeature;
let shiftsFeature: ShiftFeature;
let staffingFeature: StaffingFeature;
let scheduleFeature: ScheduleFeature;
let operationsFeature: OperationsFeature;
let refreshDashboard: (() => void) | undefined;

function startBrowserLifecycleHeartbeat(): void {
  const heartbeat = () => {
    void fetch("/api/browser/heartbeat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(browserActivity()),
      keepalive: true
    }).catch(() => undefined);
  };
  heartbeat();
  window.addEventListener("shiftplanner:draftchange", heartbeat);
  window.setInterval(heartbeat, 10_000);
  window.addEventListener("pagehide", () => {
    const payload = new Blob([JSON.stringify(browserActivity())], { type: "application/json" });
    if (navigator.sendBeacon) {
      navigator.sendBeacon("/api/browser/closed", payload);
      return;
    }
    void fetch("/api/browser/closed", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
      keepalive: true
    }).catch(() => undefined);
  });
}

function applyPersistedFilters(): void {
  const filters = loadPersistedUi().filters || {};
  const ids: Record<string, string> = {
    employeeSearch: "employee-search",
    employeeFloor: "employee-floor-filter",
    employeeEmployment: "employee-employment-filter",
    employeeActive: "employee-active-filter",
    employeeTenure: "employee-tenure-filter",
    employeeNight: "employee-night-filter",
    employeeLeader: "employee-leader-filter",
    employeeAfterNight: "employee-after-night-filter",
    employeeSupport: "employee-support-filter",
    employeeExtraEarly: "employee-extra-early-filter",
    employeeRestriction: "employee-restriction-filter",
    employeeDefault: "employee-default-filter",
    shiftSearch: "shift-search",
    shiftCategory: "shift-category-filter",
    shiftFloor: "shift-floor-filter",
    shiftWorkDay: "shift-work-day-filter",
    shiftStaffing: "shift-staffing-filter",
    shiftRequiredOne: "shift-required-one-filter",
    shiftAuto: "shift-auto-filter",
    shiftRequestOnly: "shift-request-only-filter",
    shiftPartTimeOnly: "shift-part-time-only-filter",
    shiftActive: "shift-active-filter",
    staffingShift: "staffing-shift-filter",
    staffingWeekday: "staffing-weekday-filter",
    staffingActive: "staffing-active-filter"
  };
  Object.entries(filters).forEach(([id, value]) => {
    const element = document.getElementById(ids[id] || id) as
      | HTMLInputElement
      | HTMLSelectElement
      | null;
    if (element) element.value = value;
  });
}

async function refreshMetrics(): Promise<void> {
  const stats = await api<{ employees: number; periods: number; versions: number }>("/api/stats");
  byId("metric-employees").textContent = String(stats.employees);
  byId("metric-periods").textContent = String(stats.periods);
  byId("metric-versions").textContent = String(stats.versions);
}

async function loadBootstrap(refreshFeatures = true): Promise<void> {
  const [bootstrap, groupRules, settingSummaries] = await Promise.all([
    api<Bootstrap>("/api/bootstrap"),
    api<StaffingGroupRule[]>("/api/staffing-group-rules"),
    api<EmployeeSettingSummary[]>("/api/employees/setting-summaries"),
    refreshMetrics()
  ]);
  state.employees = bootstrap.employees;
  state.employeeSettingSummaries = settingSummaries;
  state.shifts = bootstrap.shift_types;
  state.periods = bootstrap.periods;
  state.staffingGroupRules = groupRules;
  refreshDashboard?.();
  if (!refreshFeatures) return;
  employeesFeature.refresh(state.employees);
  shiftsFeature.refresh(state.shifts);
  staffingFeature.refresh(state.staffingGroupRules, state.shifts);
  scheduleFeature.refreshBootstrap();
}

async function refreshEmployeeSettingSummaries(): Promise<void> {
  state.employeeSettingSummaries = await api<EmployeeSettingSummary[]>(
    "/api/employees/setting-summaries"
  );
  employeesFeature.refreshSettingSummaries();
}

function updateDirtyStatus(): void {
  const count = dirtyDraftCount();
  const chip = byId("global-dirty-count");
  chip.textContent = count ? `このPC：未保存 ${count}区分` : "このPC：保存済み";
  chip.dataset.tone = count ? "warning" : "ok";
}

async function initialize(): Promise<void> {
  initializeNavigation();
  applyPersistedFilters();
  await loadBootstrap(false);

  employeesFeature = new EmployeeFeature({
    employees: () => state.employees,
    shifts: () => state.shifts,
    currentPeriod: () => state.period,
    settingSummaries: () => state.employeeSettingSummaries,
    onSettingSummariesInvalidated: refreshEmployeeSettingSummaries,
    onEmployeesSaved: (employees) => {
      state.employees = employees;
      void refreshEmployeeSettingSummaries();
      scheduleFeature.refreshBootstrap();
    }
  });
  shiftsFeature = new ShiftFeature({
    shifts: () => state.shifts,
    onShiftsSaved: (shifts) => {
      state.shifts = shifts;
      staffingFeature.refresh(state.staffingGroupRules, state.shifts);
      scheduleFeature.refreshBootstrap();
    }
  });
  const exceptions = initializeExceptions(() => state.period, () => staffingFeature.hasPending());
  staffingFeature = new StaffingFeature({
    groupRules: () => state.staffingGroupRules,
    shifts: () => state.shifts,
    onGroupRulesSaved: async (rules) => {
      state.staffingGroupRules = rules;
      scheduleFeature.refreshBootstrap();
      await exceptions.load();
    }
  });
  scheduleFeature = new ScheduleFeature({
    employees: () => state.employees,
    shifts: () => state.shifts,
    periods: () => state.periods,
    onPeriodChanged: (period) => {
      state.period = period;
      if (state.view === "staffing") void exceptions.load();
      employeesFeature.refreshChecks();
      refreshDashboard?.();
    },
    onVersionChanged: (version) => {
      state.version = version;
      refreshDashboard?.();
    },
    onPeriodCreated: async (period) => {
      state.periods = [period, ...state.periods.filter((item) => item.id !== period.id)];
      employeesFeature.refresh(state.employees);
    },
    onPeriodDeleted: async () => {
      await loadBootstrap(true);
    }
  });
  operationsFeature = new OperationsFeature({
    currentPeriod: () => state.period,
    onMasterImported: () => loadBootstrap(true),
    onRequestsImported: async () => {
      scheduleFeature.refreshBootstrap();
    }
  });

  const maintenance = new Maintenance();
  setDraftSaver(async () => {
    switch (state.view) {
      case "employees": return employeesFeature.savePending();
      case "shifts": return shiftsFeature.savePending();
      case "staffing":
        if (staffingFeature.hasPending() && !await staffingFeature.savePending()) return false;
        return exceptions.savePending();
      case "schedule": return scheduleFeature.savePending();
      case "operations": return maintenance.savePending();
      default: return false;
    }
  });
  employeesFeature.initialize();
  shiftsFeature.initialize();
  staffingFeature.initialize();
  scheduleFeature.initialize();
  maintenance.initialize();
  refreshDashboard = initializeDashboard(scheduleFeature);
  window.addEventListener("shiftplanner:view", () => {
    if (state.view === "staffing") void exceptions.load();
    if (state.view === "dashboard") {
      void refreshMetrics().catch(() => showMessage("概要の件数を更新できませんでした。", "error"));
    }
  });
  void operationsFeature.initialize().catch(error => showMessage(String(error), "error"));
  window.addEventListener("shiftplanner:urlstate", (event) => {
    const detail = (event as CustomEvent<Partial<PersistedUiState>>).detail;
    void scheduleFeature.applyUrlState(detail.periodId, detail.versionId).catch((error) => {
      showMessage(
        error instanceof Error ? error.message : "URLの対象期間を復元できませんでした。",
        "error"
      );
    });
  });
  window.addEventListener("shiftplanner:draftchange", updateDirtyStatus);
  await scheduleFeature.restore();
  if (!state.period) employeesFeature.refreshChecks();
  window.addEventListener("shiftplanner:view", () => {
    if (state.view === "employees") employeesFeature.refreshChecks();
  });

  updateDirtyStatus();
  startBrowserLifecycleHeartbeat();
  byId("connection-status").textContent = "接続済み";
}

document.addEventListener("DOMContentLoaded", () => {
  void initialize().catch((error) => {
    byId("connection-status").textContent = "接続エラー";
    showMessage(
      error instanceof Error ? error.message : "初期化に失敗しました。",
      "error"
    );
  });
});
