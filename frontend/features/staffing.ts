import { api, ApiRequestError } from "../core/api";
import { byId, escapeHtml, setInlineError, showMessage } from "../core/dom";
import {
  DraftStore,
  notifyDirtyProvidersChanged,
  registerDirtyProvider,
  registerDraft,
  unregisterDraft
} from "../core/draft";
import { shiftDisplay, shiftTitle } from "../core/shift-display";
import { persistUi } from "../core/state";
import type { ShiftType, StaffingGroupRule } from "../core/types";

type StaffingFeatureOptions = {
  groupRules: () => StaffingGroupRule[];
  shifts: () => ShiftType[];
  onGroupRulesSaved: (rules: StaffingGroupRule[]) => void;
};

type StaffingGroupDraftRule = StaffingGroupRule & { deleted: boolean };

export type WeekdayGroupDraft = {
  id: string;
  name: string;
  member_shift_type_ids: string[];
  floorsByDay?: Record<number, Record<string, string[]>>;
  weekdays: number[];
  min_count: number;
  active: boolean;
  deleted: boolean;
  source_ids_by_weekday: Record<string, string>;
  removed_source_rules: Array<{ id: string; weekday: number }>;
};

type StaffingGroupDraftState = {
  weekdayGroups: WeekdayGroupDraft[];
  legacyRules: StaffingGroupDraftRule[];
};

export type NewGroupFormState = {
  name: string;
  memberShiftTypeIds: string[];
  weekdays: number[];
  minCount: number;
  active: boolean;
};

const weekdays = ["月", "火", "水", "木", "金", "土", "日"];
const defaultGroupName = "新規勤務グループ";
const weekdayNamePattern =
  /(?:^|\s)(月曜(?:日)?|火曜(?:日)?|水曜(?:日)?|木曜(?:日)?|金曜(?:日)?|土曜(?:日)?|日曜(?:日)?)(?=\s|$)/g;

function sameJson(left: unknown, right: unknown): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

function todayValue(): string {
  return new Date().toISOString().slice(0, 10);
}

function normalizeGroupName(name: string): string {
  const normalized = name.replace(/\s+/g, " ").trim();
  return normalized || defaultGroupName;
}

function normalizeLegacyGroupName(name: string): string {
  return normalizeGroupName(name.replace(weekdayNamePattern, " "));
}

function weekdayLabel(weekday: number): string {
  return `${weekdays[weekday] ?? ""}曜`;
}

function sortedUniqueNumbers(values: number[]): number[] {
  return [...new Set(values)].sort((left, right) => left - right);
}

function sortedUniqueStrings(values: string[]): string[] {
  return [...new Set(values)].sort();
}

function weekdayGroupKey(rule: StaffingGroupRule): string {
  return [
    normalizeLegacyGroupName(rule.name),
    sortedUniqueStrings(rule.member_shift_type_ids).join(","),
    rule.min_count,
    String(rule.active)
  ].join("|");
}

export function buildStaffingGroupDraftsFromRules(
  rules: StaffingGroupRule[]
): StaffingGroupDraftState {
  const weekdayGroups: WeekdayGroupDraft[] = [];
  const legacyRules: StaffingGroupDraftRule[] = [];
  const groupByKey = new Map<string, WeekdayGroupDraft>();

  for (const rule of rules) {
    if (rule.scope !== "WEEKDAY" || rule.weekday === null) {
      legacyRules.push({ ...rule, deleted: false });
      continue;
    }
    const key = weekdayGroupKey(rule);
    let group = groupByKey.get(key);
    if (!group) {
      group = {
        id: `group:${weekdayGroups.length + 1}`,
        name: normalizeLegacyGroupName(rule.name),
        member_shift_type_ids: [...rule.member_shift_type_ids],
        weekdays: [],
        min_count: rule.min_count,
        active: rule.active,
        deleted: false,
        source_ids_by_weekday: {},
        removed_source_rules: []
      };
      groupByKey.set(key, group);
      weekdayGroups.push(group);
    }
    group.weekdays = sortedUniqueNumbers([...group.weekdays, rule.weekday]);
    group.source_ids_by_weekday[String(rule.weekday)] = rule.id;
    if (rule.allowed_floors && Object.keys(rule.allowed_floors).length) {
      (group.floorsByDay ??= {})[rule.weekday] = structuredClone(rule.allowed_floors);
    }
  }

  return { weekdayGroups, legacyRules };
}

export function buildStaffingGroupDraftsFromForm(
  state: NewGroupFormState,
  createId = () => `new:${crypto.randomUUID()}`
): WeekdayGroupDraft[] {
  return [
    {
      id: createId(),
      name: normalizeGroupName(state.name),
      member_shift_type_ids: [...state.memberShiftTypeIds],
      weekdays: sortedUniqueNumbers(state.weekdays),
      min_count: state.minCount,
      active: state.active,
      deleted: false,
      source_ids_by_weekday: {},
      removed_source_rules: []
    }
  ];
}

export function expandStaffingGroupDraftState(
  state: StaffingGroupDraftState
): Array<StaffingGroupRule & { deleted: boolean; client_id?: string | null }> {
  const items: Array<StaffingGroupRule & { deleted: boolean; client_id?: string | null }> = [];
  for (const legacy of state.legacyRules) {
    items.push({ ...legacy, id: legacy.id.startsWith("new:") ? "" : legacy.id });
  }

  for (const group of state.weekdayGroups) {
    for (const removed of group.removed_source_rules) {
      items.push({
        id: removed.id,
        name: group.name,
        member_shift_type_ids: [...group.member_shift_type_ids],
        scope: "WEEKDAY",
        weekday: removed.weekday,
        target_date: null,
        min_count: group.min_count,
        active: group.active,
        deleted: true
      });
    }
    if (group.deleted) {
      for (const [weekday, id] of Object.entries(group.source_ids_by_weekday)) {
        items.push({
          id,
          name: group.name,
          member_shift_type_ids: [...group.member_shift_type_ids],
          scope: "WEEKDAY",
          weekday: Number(weekday),
          target_date: null,
          min_count: group.min_count,
          active: group.active,
          deleted: true
        });
      }
      continue;
    }
    for (const weekday of sortedUniqueNumbers(group.weekdays)) {
      const sourceId = group.source_ids_by_weekday[String(weekday)];
      items.push({
        id: sourceId || "",
        client_id: sourceId ? undefined : `${group.id}:${weekday}`,
        ...(group.floorsByDay?.[weekday] && { allowed_floors: group.floorsByDay[weekday] }),
        name: group.name,
        member_shift_type_ids: [...group.member_shift_type_ids],
        scope: "WEEKDAY",
        weekday,
        target_date: null,
        min_count: group.min_count,
        active: group.active,
        deleted: false
      });
    }
  }
  return items;
}

export class StaffingFeature {
  private options: StaffingFeatureOptions;
  private selectedGroupId = "";
  private saving = false;
  private groupStore: DraftStore<StaffingGroupDraftState> | null = null;
  private unsubscribeGroups: (() => void) | null = null;
  private unregisterNewGroupDirtyProvider: (() => void) | null = null;
  private newGroup: NewGroupFormState = {
    name: defaultGroupName,
    memberShiftTypeIds: [],
    weekdays: [],
    minCount: 1,
    active: true
  };

  constructor(options: StaffingFeatureOptions) {
    this.options = options;
  }

  initialize(): void {
    this.registerNewGroupDirtyProvider();
    this.bindFilters();
    this.bindActions();
    this.renderShiftFilter();
    this.renderNewGroupForm();
    this.resetGroupStore(this.options.groupRules());
  }

  refresh(groupRules: StaffingGroupRule[], _shifts: ShiftType[]): void {
    this.renderShiftFilter();
    this.renderNewGroupForm();
    this.resetGroupStore(groupRules);
  }

  private resetGroupStore(rules: StaffingGroupRule[]): void {
    this.unsubscribeGroups?.();
    unregisterDraft("staffing-groups");
    const store = registerDraft(
      "staffing-groups",
      new DraftStore(buildStaffingGroupDraftsFromRules(rules)),
      "勤務グループ人数"
    );
    this.groupStore = store;
    this.unsubscribeGroups = store.subscribe((items) => {
      this.renderGroups(items);
      this.updateGroupStatus();
    });
  }

  private registerNewGroupDirtyProvider(): void {
    this.unregisterNewGroupDirtyProvider?.();
    this.unregisterNewGroupDirtyProvider = registerDirtyProvider(
      "staffing-group-add-form",
      "勤務グループ人数",
      () => this.hasPendingNewGroupForm(),
      () => this.resetNewGroupForm()
    );
  }

  private hasPendingNewGroupForm(): boolean {
    return (
      normalizeGroupName(this.newGroup.name) !== defaultGroupName ||
      this.newGroup.memberShiftTypeIds.length > 0 ||
      this.newGroup.weekdays.length > 0 ||
      this.newGroup.minCount !== 1 ||
      this.newGroup.active !== true
    );
  }

  private setCreating(creating: boolean): void {
    byId("staffing-group-form").hidden = !creating;
    byId("staffing-group-detail").hidden = creating;
    byId("staffing-detail-title").textContent = creating ? "勤務グループを新規作成" : "勤務グループ詳細";
    byId("staffing-group-new").setAttribute("aria-expanded", String(creating));
    setInlineError("staffing-group-error", "");
  }

  private resetNewGroupForm(): void {
    if (document.getElementById("staffing-group-form")) this.setCreating(false);
    this.newGroup = {
      name: defaultGroupName,
      memberShiftTypeIds: [],
      weekdays: [],
      minCount: 1,
      active: true
    };
    this.renderNewGroupForm();
    notifyDirtyProvidersChanged();
  }

  private updateGroupStatus(): void {
    const dirty = document.getElementById("staffing-group-dirty");
    if (dirty) dirty.textContent = `未保存 ${this.groupChangedCount()}`;
    this.renderGroupDuplicates(this.groupStore?.value || { weekdayGroups: [], legacyRules: [] });
  }

  private groupChangedCount(): number {
    if (!this.groupStore) return 0;
    const baseline = this.groupStore.baselineValue;
    const current = this.groupStore.value;
    const baselineGroups = new Map(baseline.weekdayGroups.map((item) => [item.id, item]));
    const baselineLegacy = new Map(baseline.legacyRules.map((item) => [item.id, item]));
    return (
      current.weekdayGroups.filter((item) => !sameJson(item, baselineGroups.get(item.id))).length +
      current.legacyRules.filter((item) => !sameJson(item, baselineLegacy.get(item.id))).length
    );
  }

  private filters(): Record<string, string> {
    return {
      staffingShift:
        (document.getElementById("staffing-shift-filter") as HTMLSelectElement | null)?.value ||
        "",
      staffingWeekday:
        (document.getElementById("staffing-weekday-filter") as HTMLSelectElement | null)?.value ||
        "",
      staffingActive:
        (document.getElementById("staffing-active-filter") as HTMLSelectElement | null)?.value ||
        ""
    };
  }

  private filteredGroups(items: WeekdayGroupDraft[]): WeekdayGroupDraft[] {
    const filters = this.filters();
    return items.filter(
        (item) =>
        !item.deleted &&
        (!filters.staffingShift || item.member_shift_type_ids.includes(filters.staffingShift)) &&
        (!filters.staffingWeekday || item.weekdays.includes(Number(filters.staffingWeekday))) &&
        (!filters.staffingActive || String(item.active) === filters.staffingActive)
    );
  }

  private shiftOptions(excludedIds: string[]): string {
    const excluded = new Set(excludedIds);
    return this.options
      .shifts()
      .filter((shift) => shift.active && !excluded.has(shift.id))
      .sort((a, b) => a.display_order - b.display_order)
      .map(
        (shift) =>
          `<option value="${escapeHtml(shift.id)}" title="${escapeHtml(shiftTitle(shift))}">${escapeHtml(
            shiftDisplay(shift)
          )}</option>`
      )
      .join("");
  }

  private shiftLabel(shiftId: string): string {
    const shift = this.options.shifts().find((item) => item.id === shiftId);
    return shift ? shiftDisplay(shift) : `不明な勤務 ${shiftId}`;
  }

  private shiftTitleById(shiftId: string): string {
    const shift = this.options.shifts().find((item) => item.id === shiftId);
    return shift ? shiftTitle(shift) : `不明な勤務 ${shiftId}`;
  }

  private shiftTagList(values: string[], removeAttribute: string): string {
    if (!values.length) {
      return '<span class="text-sm text-slate-500">未選択</span>';
    }
    return values
      .map(
        (shiftId) =>
          `<span class="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-1 text-xs font-semibold text-slate-700" title="${escapeHtml(
            this.shiftTitleById(shiftId)
          )}">
            ${escapeHtml(this.shiftLabel(shiftId))}
            <button type="button" class="text-slate-500 hover:text-red-700" ${removeAttribute}="${escapeHtml(
              shiftId
            )}" aria-label="${escapeHtml(this.shiftLabel(shiftId))}を削除">×</button>
          </span>`
      )
      .join("");
  }

  private weekdayOptions(selectedWeekdays: number[]): string {
    const selected = new Set(selectedWeekdays);
    return weekdays
      .map((label, value) =>
        selected.has(value) ? "" : `<option value="${value}">${label}曜</option>`
      )
      .join("");
  }

  private weekdayTagList(values: number[], removeAttribute: string): string {
    if (!values.length) {
      return '<span class="text-sm text-slate-500">未選択</span>';
    }
    return sortedUniqueNumbers(values)
      .map(
        (weekday) =>
          `<span class="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-1 text-xs font-semibold text-slate-700">
            ${weekdayLabel(weekday)}
            <button type="button" class="text-slate-500 hover:text-red-700" ${removeAttribute}="${weekday}" aria-label="${weekdayLabel(
              weekday
            )}を削除">×</button>
          </span>`
      )
      .join("");
  }

  private renderNewGroupForm(): void {
    const name = document.getElementById("staffing-group-add-name") as HTMLInputElement | null;
    const minCount = document.getElementById("staffing-group-add-min-count") as HTMLInputElement | null;
    const active = document.getElementById("staffing-group-add-active") as HTMLSelectElement | null;
    const shiftSelect = document.getElementById("staffing-group-add-shift-select") as HTMLSelectElement | null;
    const weekdaySelect = document.getElementById("staffing-group-add-weekday-select") as HTMLSelectElement | null;
    const shiftList = document.getElementById("staffing-group-add-shift-list");
    const weekdayList = document.getElementById("staffing-group-add-weekday-list");
    if (!name || !minCount || !active || !shiftSelect || !weekdaySelect || !shiftList || !weekdayList) {
      console.warn("Staffing group add form is not available; skipping render.");
      return;
    }
    name.value = this.newGroup.name;
    minCount.value = String(this.newGroup.minCount);
    active.value = String(this.newGroup.active);
    shiftSelect.innerHTML = this.shiftOptions(this.newGroup.memberShiftTypeIds);
    weekdaySelect.innerHTML = this.weekdayOptions(this.newGroup.weekdays);
    shiftList.innerHTML = this.shiftTagList(
      this.newGroup.memberShiftTypeIds,
      "data-remove-new-shift"
    );
    weekdayList.innerHTML = this.weekdayTagList(
      this.newGroup.weekdays,
      "data-remove-new-weekday"
    );
    this.bindNewGroupTagRemoval();
  }

  private bindNewGroupTagRemoval(): void {
    const shiftList = document.getElementById("staffing-group-add-shift-list");
    const weekdayList = document.getElementById("staffing-group-add-weekday-list");
    if (!shiftList || !weekdayList) {
      console.warn("Staffing group tag lists are not available; skipping tag binding.");
      return;
    }
    shiftList
      .querySelectorAll<HTMLButtonElement>("[data-remove-new-shift]")
      .forEach((button) => {
        button.addEventListener("click", () => {
          const shiftId = button.dataset.removeNewShift || "";
          this.newGroup.memberShiftTypeIds = this.newGroup.memberShiftTypeIds.filter(
            (id) => id !== shiftId
          );
          this.renderNewGroupForm();
          notifyDirtyProvidersChanged();
        });
      });
    weekdayList
      .querySelectorAll<HTMLButtonElement>("[data-remove-new-weekday]")
      .forEach((button) => {
        button.addEventListener("click", () => {
          const weekday = Number(button.dataset.removeNewWeekday);
          this.newGroup.weekdays = this.newGroup.weekdays.filter((item) => item !== weekday);
          this.renderNewGroupForm();
          notifyDirtyProvidersChanged();
        });
      });
  }

  private renderGroups(state: StaffingGroupDraftState): void {
    const tableBody = document.getElementById("staffing-group-table-body");
    if (!tableBody) {
      console.warn("Staffing group table is not available; skipping render.");
      return;
    }
    const groups = this.filteredGroups(state.weekdayGroups);
    const selected = groups.find((group) => group.id === this.selectedGroupId) ?? groups[0];
    this.selectedGroupId = selected?.id ?? "";
    tableBody.innerHTML = groups.map((group) => `
      <tr data-staffing-group-id="${escapeHtml(group.id)}" class="${group === selected ? "is-current" : ""}">
        ${this.groupFields(group, false)}
        <td>
          <button type="button" class="button-secondary" data-action="detail-group">詳細</button>
          <button type="button" class="button-secondary" data-action="duplicate-group">複製</button>
          <button type="button" class="button-danger" data-action="delete-group">削除</button>
        </td>
      </tr>`).join("");
    this.bindGroupRows(tableBody);
    this.renderGroupDetail(selected);
  }

  private groupFields(group: WeekdayGroupDraft, detail: boolean): string {
    const fields = [
      `<input data-group-field="name" value="${escapeHtml(group.name)}" aria-label="名称">`,
      `<div class="min-w-48">
              <div class="flex gap-2">
                <select data-group-shift-select class="field-input" aria-label="対象勤務を選択">${this.shiftOptions(
                  group.member_shift_type_ids
                )}</select>
                <button type="button" class="button-secondary min-h-8 shrink-0 px-2" data-action="add-group-shift">追加</button>
              </div>
              <div class="mt-2 flex flex-wrap gap-2">${this.shiftTagList(
                group.member_shift_type_ids,
                "data-remove-group-shift"
              )}</div>
            </div>`,
      `<div class="min-w-40">
              <div class="flex gap-2">
                <select data-group-weekday-select class="field-input" aria-label="曜日を選択">${this.weekdayOptions(
                  group.weekdays
                )}</select>
                <button type="button" class="button-secondary min-h-8 shrink-0 px-2" data-action="add-group-weekday">追加</button>
              </div>
              <div class="mt-2 flex flex-wrap gap-2">${this.weekdayTagList(
                group.weekdays,
                "data-remove-group-weekday"
              )}</div>
            </div>`,
      `<input data-group-field="min_count" type="number" min="0" max="99" value="${
            group.min_count
          }" aria-label="下限人数">`,
      `<select data-group-field="active" aria-label="適用状態"><option value="true" ${
            group.active ? "selected" : ""
          }>適用中</option><option value="false" ${group.active ? "" : "selected"}>適用停止</option></select>`
    ];
    if (!detail) {
      fields[0] = `<span data-group-name>${escapeHtml(group.name)}</span>`;
      fields[1] = escapeHtml(group.member_shift_type_ids.map((id) => this.shiftLabel(id)).join("、") || "未選択");
      fields[2] = group.weekdays.map(weekdayLabel).join("、") || "未選択";
    }
    const labels = ["名称", "対象勤務", "曜日", "下限人数", "適用状態"];
    return fields.map((field, index) => detail
      ? `<div class="mt-2"><div>${labels[index]}</div>${field}</div>`
      : `<td>${field}</td>`).join("");
  }

  private floorEditor(group: WeekdayGroupDraft): string {
    if (!group.weekdays.length || !group.member_shift_type_ids.length) return "";
    const options = [
      ["", "制限なし"], ["3F", "3階"], ["4F", "4階"], ["COMMON", "共通"],
      ["3F,COMMON", "3階・共通"], ["4F,COMMON", "4階・共通"], ["3F,4F", "3階・4階"]
    ];
    return `<section class="mt-3 border-t pt-3">
      <h4 class="font-semibold">自動配置の所属</h4>
      <p class="my-2 text-xs text-slate-600">曜日を開いて勤務ごとに選択します。所属は他階応援より優先し、明示した勤務希望は維持します。複数のグループに該当する場合は、すべての条件を満たす職員が対象です。</p>
      ${group.weekdays.map(day => {
        const rules = group.floorsByDay?.[day] ?? {};
        const count = Object.keys(rules).length;
        return `<details class="border-t py-2">
          <summary class="cursor-pointer">${weekdays[day]}曜日 <span class="text-xs text-slate-600" data-floor-summary>${count ? count + "区分を制限" : "制限なし"}</span></summary>
          ${group.member_shift_type_ids.map(sid => {
            const label = escapeHtml(this.shiftLabel(sid));
            const value = [...(rules[sid] ?? [])].sort().join(",");
            return `<label class="mt-2 flex items-center justify-between gap-2">
              <span class="break-all">${label}</span>
              <select class="field-input" style="width: 9rem" aria-label="${weekdays[day]}曜 ${label}の所属"
                data-floor-day="${day}" data-floor-shift="${escapeHtml(sid)}">
                ${options.map(([key, text]) => `<option value="${key}" ${key === value ? "selected" : ""}>${text}</option>`).join("")}
              </select></label>`;
          }).join("")}</details>`;
      }).join("")}</section>`;
  }

  private renderGroupDetail(group?: WeekdayGroupDraft): void {
    const detail = byId("staffing-group-detail");
    detail.innerHTML = group
      ? `<div data-staffing-group-id="${escapeHtml(group.id)}">${this.groupFields(group, true)}${this.floorEditor(group)}</div>`
      : "勤務グループを選択してください。";
    this.bindGroupRows(detail);
  }

  private findGroup(state: StaffingGroupDraftState, id: string): WeekdayGroupDraft | undefined {
    return state.weekdayGroups.find((item) => item.id === id);
  }

  private updateGroupField(
    id: string,
    field: "name" | "min_count" | "active",
    value: string | number | boolean,
    render = false
  ): void {
    this.groupStore?.mutate((state) => {
      const group = this.findGroup(state, id);
      if (!group) return;
      if (field === "name") group.name = normalizeGroupName(String(value));
      if (field === "min_count") group.min_count = Number(value);
      if (field === "active") group.active = Boolean(value);
    }, render);
    if (!render) this.updateGroupStatus();
  }

  private bindGroupRows(container: HTMLElement): void {
    container.querySelectorAll<HTMLElement>("[data-staffing-group-id]").forEach((row) => {
        const id = row.dataset.staffingGroupId || "";
        row.querySelectorAll<HTMLSelectElement>("[data-floor-day]").forEach(input => {
          input.addEventListener("change", () => {
            const day = Number(input.dataset.floorDay);
            const sid = input.dataset.floorShift!;
            this.groupStore?.mutate(state => {
              const group = this.findGroup(state, id);
              if (!group) return;
              const rules = ((group.floorsByDay ??= {})[day] ??= {});
              if (input.value) rules[sid] = input.value.split(",");
              else delete rules[sid];
              const count = Object.keys(rules).length;
              input.closest("details")!.querySelector("[data-floor-summary]")!.textContent =
                count ? count + "区分を制限" : "制限なし";
            }, false);
            this.updateGroupStatus();
          });
        });
        const select = () => {
          if (!row.isConnected || id === this.selectedGroupId || !this.groupStore) return;
          this.selectedGroupId = id;
          container.querySelector(".is-current")?.classList.remove("is-current");
          row.classList.add("is-current");
          this.renderGroupDetail(this.findGroup(this.groupStore.value, id));
        };
        // Focusing a row by tab or mouse must not discard a draft before click.
        row.addEventListener("focusin", () => {
          if (byId("staffing-group-form").hidden) select();
        });
        row.addEventListener("click", event => {
          if (byId("staffing-group-form").hidden) return;
          if (this.hasPendingNewGroupForm() &&
              !window.confirm("入力中の新規グループを破棄して一覧に戻りますか？")) {
            event.preventDefault();
            event.stopImmediatePropagation();
            return;
          }
          this.resetNewGroupForm();
        }, true);
        row.addEventListener("click", select);
        row.addEventListener("input", (event) => {
          if (byId("staffing-group-form").hidden) select();
          const input = event.target as HTMLInputElement;
          const field = input.dataset.groupField;
          if (field !== "name" && field !== "min_count") return;
          const other = container.id === "staffing-group-detail"
            ? byId("staffing-group-table-body").querySelector(".is-current")
            : byId("staffing-group-detail");
          if (field === "name") {
            const label = other?.querySelector("[data-group-name]");
            if (label) label.textContent = input.value;
            return;
          }
          const peer = other?.querySelector<HTMLInputElement>(`[data-group-field="${field}"]`);
          if (peer) peer.value = input.value;
        });
        row.querySelector("[data-action='duplicate-group']")?.addEventListener("click", (event) => {
          event.stopPropagation();
          this.groupStore?.mutate((state) => {
            const source = this.findGroup(state, id);
            if (!source) return;
            const [copy] = buildStaffingGroupDraftsFromForm({
              name: source.name + "（複製）",
              memberShiftTypeIds: [...source.member_shift_type_ids],
              weekdays: [...source.weekdays],
              minCount: source.min_count,
              active: source.active
            });
            if (source.floorsByDay) copy.floorsByDay = structuredClone(source.floorsByDay);
            this.selectedGroupId = copy.id;
            state.weekdayGroups.splice(state.weekdayGroups.indexOf(source) + 1, 0, copy);
          });
        });
        row.querySelector<HTMLInputElement>("[data-group-field='name']")?.addEventListener(
          "input",
          (event) => {
            this.updateGroupField(id, "name", (event.currentTarget as HTMLInputElement).value);
          }
        );
        row.querySelector<HTMLInputElement>("[data-group-field='min_count']")?.addEventListener(
          "input",
          (event) => {
            this.updateGroupField(
              id,
              "min_count",
              Number((event.currentTarget as HTMLInputElement).value)
            );
          }
        );
        row.querySelector<HTMLSelectElement>("[data-group-field='active']")?.addEventListener(
          "change",
          (event) => {
            this.updateGroupField(
              id,
              "active",
              (event.currentTarget as HTMLSelectElement).value === "true",
              true
            );
          }
        );
        row.querySelector<HTMLButtonElement>("[data-action='add-group-shift']")?.addEventListener(
          "click",
          () => {
            const shiftId = row.querySelector<HTMLSelectElement>("[data-group-shift-select]")?.value;
            if (!shiftId) return;
            this.groupStore?.mutate((state) => {
              const group = this.findGroup(state, id);
              if (group && !group.member_shift_type_ids.includes(shiftId)) {
                group.member_shift_type_ids.push(shiftId);
              }
            });
          }
        );
        row.querySelectorAll<HTMLButtonElement>("[data-remove-group-shift]").forEach((button) => {
          button.addEventListener("click", () => {
            const shiftId = button.dataset.removeGroupShift || "";
            this.groupStore?.mutate((state) => {
              const group = this.findGroup(state, id);
              if (group) {
                for (const day of Object.values(group.floorsByDay ?? {})) delete day[shiftId];
                group.member_shift_type_ids = group.member_shift_type_ids.filter(
                  (item) => item !== shiftId
                );
              }
            });
          });
        });
        row.querySelector<HTMLButtonElement>("[data-action='add-group-weekday']")?.addEventListener(
          "click",
          () => {
            const weekday = Number(
              row.querySelector<HTMLSelectElement>("[data-group-weekday-select]")?.value
            );
            if (Number.isNaN(weekday)) return;
            this.groupStore?.mutate((state) => {
              const group = this.findGroup(state, id);
              if (!group || group.weekdays.includes(weekday)) return;
              const restored = group.removed_source_rules.find((item) => item.weekday === weekday);
              if (restored) {
                group.source_ids_by_weekday[String(weekday)] = restored.id;
                group.removed_source_rules = group.removed_source_rules.filter(
                  (item) => item.weekday !== weekday
                );
              }
              group.weekdays = sortedUniqueNumbers([...group.weekdays, weekday]);
            });
          }
        );
        row.querySelectorAll<HTMLButtonElement>("[data-remove-group-weekday]").forEach((button) => {
          button.addEventListener("click", () => {
            const weekday = Number(button.dataset.removeGroupWeekday);
            this.groupStore?.mutate((state) => {
              const group = this.findGroup(state, id);
              if (!group) return;
              const sourceId = group.source_ids_by_weekday[String(weekday)];
              if (sourceId) {
                group.removed_source_rules.push({ id: sourceId, weekday });
                delete group.source_ids_by_weekday[String(weekday)];
              }
              group.weekdays = group.weekdays.filter((item) => item !== weekday);
            });
          });
        });
        row.querySelector<HTMLButtonElement>("[data-action='delete-group']")?.addEventListener(
          "click",
          () => {
            this.groupStore?.mutate((state) => {
              const index = state.weekdayGroups.findIndex((item) => item.id === id);
              if (index < 0) return;
              if (state.weekdayGroups[index].id.startsWith("new:")) {
                state.weekdayGroups.splice(index, 1);
              } else {
                state.weekdayGroups[index].deleted = true;
              }
            });
          }
        );
      });
  }

  private groupDuplicateMessages(
    state: StaffingGroupDraftState = this.groupStore?.value || {
      weekdayGroups: [],
      legacyRules: []
    }
  ): string[] {
    const seen = new Map<string, number>();
    const messages: string[] = [];
    let row = 0;
    for (const group of state.weekdayGroups) {
      if (!group.active || group.deleted) continue;
      row += 1;
      for (const weekday of group.weekdays) {
        const key = [sortedUniqueStrings(group.member_shift_type_ids).join(","), weekday].join("|");
        const previous = seen.get(key);
        if (previous !== undefined) {
          messages.push(`${previous}行目と${row}行目が同じ対象勤務・曜日です。`);
        } else {
          seen.set(key, row);
        }
      }
    }
    return messages;
  }

  private renderGroupDuplicates(state: StaffingGroupDraftState): void {
    const warning = document.getElementById("staffing-group-duplicate-warning");
    if (!warning) return;
    const messages = this.groupDuplicateMessages(state);
    warning.textContent = messages.join(" ");
    warning.classList.toggle("hidden", messages.length === 0);
  }

  private renderShiftFilter(): void {
    const select = document.getElementById("staffing-shift-filter") as HTMLSelectElement | null;
    if (!select) {
      console.warn("Staffing shift filter is not available; skipping render.");
      return;
    }
    const selected = select.value;
    const options = this.options
      .shifts()
      .map(
        (shift) =>
          `<option value="${escapeHtml(shift.id)}" title="${escapeHtml(
            shiftTitle(shift)
          )}">${escapeHtml(shiftDisplay(shift))}</option>`
      )
      .join("");
    select.innerHTML = `<option value="">すべて</option>${options}`;
    select.value = selected;
  }

  private bindFilters(): void {
    ["staffing-shift-filter", "staffing-weekday-filter", "staffing-active-filter"].forEach((id) => {
      const element = document.getElementById(id) as HTMLSelectElement | null;
      if (!element) return;
      element.addEventListener("change", () => {
        persistUi({ filters: { ...this.filters() } });
        this.renderGroups(this.groupStore?.value || { weekdayGroups: [], legacyRules: [] });
      });
    });
  }

  private bindActions(): void {
    const requiredIds = [
      "staffing-group-new",
      "staffing-group-cancel",
      "staffing-group-form",
      "staffing-group-add-name",
      "staffing-group-add",
      "staffing-group-add-min-count",
      "staffing-group-add-active",
      "staffing-group-add-shift",
      "staffing-group-add-shift-select",
      "staffing-group-add-weekday",
      "staffing-group-add-weekday-select",
      "staffing-group-reset",
      "staffing-group-save",
      "staffing-group-section"
    ];
    if (requiredIds.some((id) => !document.getElementById(id))) {
      console.warn("Staffing group add form is not available; skipping action binding.");
      return;
    }
    byId("staffing-group-new").addEventListener("click", () => {
      this.setCreating(true);
      const name = byId<HTMLInputElement>("staffing-group-add-name");
      name.focus();
      name.select();
    });
    byId("staffing-group-cancel").addEventListener("click", () => {
      this.resetNewGroupForm();
      byId("staffing-group-new").focus();
    });
    byId("staffing-group-add").addEventListener("click", () => this.addGroupRulesFromForm());
    byId<HTMLInputElement>("staffing-group-add-name").addEventListener("input", (event) => {
      this.newGroup.name = (event.currentTarget as HTMLInputElement).value;
      notifyDirtyProvidersChanged();
    });
    byId<HTMLInputElement>("staffing-group-add-min-count").addEventListener("input", (event) => {
      this.newGroup.minCount = Number((event.currentTarget as HTMLInputElement).value);
      notifyDirtyProvidersChanged();
    });
    byId<HTMLSelectElement>("staffing-group-add-active").addEventListener("change", (event) => {
      this.newGroup.active = (event.currentTarget as HTMLSelectElement).value === "true";
      notifyDirtyProvidersChanged();
    });
    byId("staffing-group-add-shift").addEventListener("click", () => {
      const shiftId = byId<HTMLSelectElement>("staffing-group-add-shift-select").value;
      if (shiftId && !this.newGroup.memberShiftTypeIds.includes(shiftId)) {
        this.newGroup.memberShiftTypeIds.push(shiftId);
        this.renderNewGroupForm();
        notifyDirtyProvidersChanged();
      }
    });
    byId("staffing-group-add-weekday").addEventListener("click", () => {
      const weekday = Number(byId<HTMLSelectElement>("staffing-group-add-weekday-select").value);
      if (!Number.isNaN(weekday) && !this.newGroup.weekdays.includes(weekday)) {
        this.newGroup.weekdays.push(weekday);
        this.renderNewGroupForm();
        notifyDirtyProvidersChanged();
      }
    });
    byId("staffing-group-reset").addEventListener("click", () => {
      this.groupStore?.reset();
      this.resetNewGroupForm();
    });
    byId("staffing-group-save").addEventListener("click", () => void this.saveGroups());
    document.addEventListener("keydown", (event) => {
      if (this.saving) return;
      const section = document.getElementById("staffing-group-section");
      if (!section || section.closest("[data-panel]")?.hasAttribute("hidden")) {
        return;
      }
      if (!(event.ctrlKey || event.metaKey)) return;
      if (event.key.toLowerCase() === "z") {
        event.preventDefault();
        event.shiftKey ? this.groupStore?.redo() : this.groupStore?.undo();
      } else if (event.key.toLowerCase() === "y") {
        event.preventDefault();
        this.groupStore?.redo();
      }
    });
  }

  private addGroupRulesFromForm(): void {
    if (!this.options.shifts().some((shift) => shift.active)) {
      setInlineError("staffing-group-error", "使用中の勤務区分を先に登録してください。");
      return;
    }
    if (!this.newGroup.memberShiftTypeIds.length) {
      setInlineError("staffing-group-error", "対象勤務を1件以上追加してください。");
      return;
    }
    if (!this.newGroup.weekdays.length) {
      setInlineError("staffing-group-error", "曜日を1件以上追加してください。");
      return;
    }
    if (Number.isNaN(this.newGroup.minCount) || this.newGroup.minCount < 0 || this.newGroup.minCount > 99) {
      setInlineError("staffing-group-error", "下限人数は0〜99で入力してください。");
      return;
    }
    setInlineError("staffing-group-error", "");
    const groups = buildStaffingGroupDraftsFromForm(this.newGroup);
    if (!this.filteredGroups(groups).length) {
      const filters = this.filters();
      const group = groups[0];
      if (!group.member_shift_type_ids.includes(filters.staffingShift)) {
        byId<HTMLSelectElement>("staffing-shift-filter").value = "";
      }
      if (!group.weekdays.includes(Number(filters.staffingWeekday))) {
        byId<HTMLSelectElement>("staffing-weekday-filter").value = "";
      }
      if (String(group.active) !== filters.staffingActive) {
        byId<HTMLSelectElement>("staffing-active-filter").value = "";
      }
      persistUi({ filters: { ...this.filters() } });
    }
    this.selectedGroupId = groups[0].id;
    this.groupStore?.mutate((state) => {
      state.weekdayGroups.push(...groups);
    });
    this.resetNewGroupForm();
    byId("staffing-group-detail").querySelector<HTMLInputElement>("[data-group-field='name']")?.focus();
  }

  public hasPending(): boolean {
    return Boolean(this.groupStore?.dirty || this.hasPendingNewGroupForm());
  }

  public async savePending(): Promise<boolean> {
    return await this.saveGroups();
  }

  private async saveGroups(): Promise<boolean> {
    if (!this.groupStore || this.saving) return false;
    if (this.hasPendingNewGroupForm()) {
      setInlineError("staffing-group-error", "入力中のグループがあります。「勤務グループを追加」を押してから保存してください。");
      return false;
    }
    const state = this.groupStore.value;
    if (
      state.weekdayGroups.some(
        (item) => !item.deleted && item.member_shift_type_ids.length === 0
      )
    ) {
      setInlineError("staffing-group-error", "対象勤務が空の勤務グループがあります。");
      return false;
    }
    if (state.weekdayGroups.some((item) => !item.deleted && item.weekdays.length === 0)) {
      setInlineError("staffing-group-error", "曜日が未設定の勤務グループがあります。");
      return false;
    }
    if (
      state.weekdayGroups.some(
        (item) =>
          !item.deleted &&
          (Number.isNaN(item.min_count) || item.min_count < 0 || item.min_count > 99)
      )
    ) {
      setInlineError("staffing-group-error", "下限人数は0〜99で入力してください。");
      return false;
    }
    const duplicates = this.groupDuplicateMessages(state);
    if (duplicates.length) {
      setInlineError("staffing-group-error", duplicates.join("\n"));
      return false;
    }
    setInlineError("staffing-group-error", "");
    const payloadItems = expandStaffingGroupDraftState(state).map((item) => ({
      ...item,
      id: item.id && !item.id.startsWith("new:") ? item.id : null
    }));
    const panel = byId("staffing-group-section").closest<HTMLElement>("[data-panel]");
    if (!panel) return false;
    const wasInert = Boolean(panel.inert);
    this.saving = true;
    panel.inert = true;
    try {
      const result = await api<{ items: StaffingGroupRule[] }>(
        "/api/staffing-group-rules/batch",
        {
          method: "PUT",
          body: JSON.stringify({ items: payloadItems })
        }
      );
      await this.options.onGroupRulesSaved(result.items);
      this.resetGroupStore(result.items);
      showMessage("勤務グループ人数ルールを保存しました。");
      return true;
    } catch (error) {
      setInlineError(
        "staffing-group-error",
        error instanceof ApiRequestError
          ? error.message
          : "勤務グループ人数ルールを保存できませんでした。"
      );
      return false;
    } finally {
      panel.inert = wasInert;
      this.saving = false;
    }
  }
}
