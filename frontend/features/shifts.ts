import { api, ApiRequestError } from "../core/api";
import { byId, escapeHtml, setInlineError, showMessage } from "../core/dom";
import { DraftStore, registerDraft, unregisterDraft } from "../core/draft";
import { shiftDisplay, shiftTitle } from "../core/shift-display";
import { persistUi } from "../core/state";
import type { ShiftType } from "../core/types";

type ShiftFeatureOptions = {
  shifts: () => ShiftType[];
  onShiftsSaved: (shifts: ShiftType[]) => void;
};

const categories = [
  ["EARLY", "早出"],
  ["DAY", "日勤"],
  ["LATE", "遅出"],
  ["NIGHT", "夜勤"],
  ["POST_NIGHT", "明け"],
  ["REST", "休み"],
  ["PAID_LEAVE", "有休"],
  ["ABSENCE", "欠勤"],
  ["TRAINING", "研修"],
  ["TRAVEL", "出張"],
  ["OTHER", "その他"]
];

const floors = [
  ["3F", "3階"],
  ["4F", "4階"],
  ["COMMON", "共通"],
  ["NONE", "指定なし"]
];

function optionList(items: string[][], value: string): string {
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

function flagLabel(value: boolean): string {
  const label = value ? "有" : "無";
  const className = value ? "flag-badge is-enabled" : "flag-badge";
  return `<span class="${className}">${label}</span>`;
}

function activeLabel(value: boolean): string {
  const label = value ? "使用中" : "使用停止";
  const className = value ? "flag-badge is-active" : "flag-badge";
  return `<span class="${className}">${label}</span>`;
}

function matchesBooleanFilter(value: boolean, filter: string): boolean {
  return !filter || String(value) === filter;
}

type DropPosition = "before" | "after";

function shiftOrderCompare(a: ShiftType, b: ShiftType): number {
  return a.display_order - b.display_order || a.code.localeCompare(b.code);
}

function renumberShifts(ordered: ShiftType[]): ShiftType[] {
  return ordered.map((shift, index) => ({
    ...shift,
    display_order: (index + 1) * 10
  }));
}

export function reorderShiftsForVisibleDrop(
  shifts: ShiftType[],
  visibleShiftIds: string[],
  draggingShiftId: string,
  targetShiftId: string,
  dropPosition: DropPosition
): ShiftType[] {
  if (draggingShiftId === targetShiftId) return shifts;
  const visibleIds = new Set(visibleShiftIds);
  if (!visibleIds.has(draggingShiftId) || !visibleIds.has(targetShiftId)) {
    return shifts;
  }

  const ordered = [...shifts].sort(shiftOrderCompare);
  const draggingIndex = ordered.findIndex((shift) => shift.id === draggingShiftId);
  if (draggingIndex < 0) return shifts;
  const [draggingShift] = ordered.splice(draggingIndex, 1);
  const targetIndex = ordered.findIndex((shift) => shift.id === targetShiftId);
  if (targetIndex < 0) return shifts;
  ordered.splice(dropPosition === "before" ? targetIndex : targetIndex + 1, 0, draggingShift);
  return renumberShifts(ordered);
}

export class ShiftFeature {
  private options: ShiftFeatureOptions;
  private saving = false;
  private store: DraftStore<ShiftType[]> | null = null;
  private unsubscribe: (() => void) | null = null;
  private currentId: string | null = null;
  private listEditing = false;
  private sorting = false;
  private draggingShiftId: string | null = null;
  private dragOverShiftId: string | null = null;
  private dropPosition: DropPosition = "before";

  constructor(options: ShiftFeatureOptions) {
    this.options = options;
  }

  initialize(): void {
    this.bindFilters();
    this.bindActions();
    this.resetStore(this.options.shifts());
  }

  refresh(shifts: ShiftType[]): void {
    this.resetStore(shifts);
  }

  private resetStore(shifts: ShiftType[]): void {
    this.unsubscribe?.();
    unregisterDraft("shift-master");
    this.store = registerDraft("shift-master", new DraftStore(shifts), "勤務区分");
    this.unsubscribe = this.store.subscribe((items) => {
      this.render(items);
      byId("shift-dirty").textContent = `未保存 ${this.changedCount()}`;
    });
  }

  private changedCount(): number {
    if (!this.store) return 0;
    const baseline = new Map(this.store.baselineValue.map((item) => [item.id, item]));
    return this.store.value.filter(
      (item) => JSON.stringify(item) !== JSON.stringify(baseline.get(item.id))
    ).length;
  }

  private filters(): Record<string, string> {
    return {
      shiftSearch: byId<HTMLInputElement>("shift-search").value,
      shiftCategory: byId<HTMLSelectElement>("shift-category-filter").value,
      shiftFloor: byId<HTMLSelectElement>("shift-floor-filter").value,
      shiftWorkDay: byId<HTMLSelectElement>("shift-work-day-filter").value,
      shiftStaffing: byId<HTMLSelectElement>("shift-staffing-filter").value,
      shiftRequiredOne: byId<HTMLSelectElement>("shift-required-one-filter").value,
      shiftAuto: byId<HTMLSelectElement>("shift-auto-filter").value,
      shiftRequestOnly: byId<HTMLSelectElement>("shift-request-only-filter").value,
      shiftPartTimeOnly: byId<HTMLSelectElement>("shift-part-time-only-filter").value,
      shiftActive: byId<HTMLSelectElement>("shift-active-filter").value
    };
  }

  private filtered(items: ShiftType[]): ShiftType[] {
    const filters = this.filters();
    const search = filters.shiftSearch.trim().toLowerCase();
    return items
      .filter(
        (item) =>
          (!search || item.symbol.toLowerCase().includes(search)) &&
          (!filters.shiftCategory || item.category === filters.shiftCategory) &&
          (!filters.shiftFloor || item.floor === filters.shiftFloor) &&
          matchesBooleanFilter(item.counts_as_work_day, filters.shiftWorkDay) &&
          matchesBooleanFilter(item.counts_toward_staffing, filters.shiftStaffing) &&
          matchesBooleanFilter(item.requires_one_staffing, filters.shiftRequiredOne) &&
          matchesBooleanFilter(item.allow_without_staffing_rule, filters.shiftAuto) &&
          matchesBooleanFilter(item.request_only, filters.shiftRequestOnly) &&
          matchesBooleanFilter(item.part_time_only, filters.shiftPartTimeOnly) &&
          (!filters.shiftActive || String(item.active) === filters.shiftActive)
      )
      .sort(shiftOrderCompare);
  }

  private displayCells(shift: ShiftType): string {
    return `
          <td class="font-medium text-slate-950" title="${escapeHtml(shiftTitle(shift))}">${escapeHtml(shift.symbol)}</td>
          <td>${escapeHtml(labelFor(categories, shift.category))}</td>
          <td>${escapeHtml(labelFor(floors, shift.floor))}</td>
          <td>${flagLabel(shift.counts_as_work_day)}</td>
          <td>${flagLabel(shift.counts_toward_staffing)}</td>
          <td>${flagLabel(shift.requires_one_staffing)}</td>
          <td>${flagLabel(shift.allow_without_staffing_rule)}</td>
          <td>${flagLabel(shift.request_only)}</td>
          <td>${flagLabel(shift.part_time_only)}</td>
          <td>${activeLabel(shift.active)}</td>
    `;
  }

  private render(items: ShiftType[]): void {
    byId("shift-table-body").innerHTML = this.filtered(items)
      .map((shift) => {
        const sortHandle = this.sorting
          ? `<button type="button" class="employee-drag-handle" draggable="true" data-drag-handle aria-label="${escapeHtml(
              `${shiftDisplay(shift)}をドラッグして並べ替え`
            )}" title="ドラッグして並べ替え">↕</button>`
          : "";
        const rowClass = [
          shift.id === this.currentId ? "is-current" : "",
          this.sorting ? "is-sortable" : "",
          shift.id === this.draggingShiftId ? "is-dragging" : "",
          shift.id === this.dragOverShiftId && this.dropPosition === "before"
            ? "is-drop-before"
            : "",
          shift.id === this.dragOverShiftId && this.dropPosition === "after"
            ? "is-drop-after"
            : ""
        ].filter(Boolean).join(" ");
        return `<tr data-shift-id="${escapeHtml(shift.id)}" class="${rowClass}" tabindex="0" aria-selected="${
          shift.id === this.currentId ? "true" : "false"
        }">
          <td><div class="employee-sort-cell">${sortHandle}</div></td>
          ${this.listEditing ? `
          <td><input data-shift-field="symbol" aria-label="記号" value="${escapeHtml(shift.symbol)}" title="${escapeHtml(shiftTitle(shift))}"></td>
          <td><select data-shift-field="category" aria-label="分類">${optionList(categories, shift.category)}</select></td>
          <td><select data-shift-field="floor" aria-label="所属">${optionList(floors, shift.floor)}</select></td>
          <td><input type="checkbox" data-shift-field="counts_as_work_day" aria-label="勤務日" ${shift.counts_as_work_day ? "checked" : ""}></td>
          <td><input type="checkbox" data-shift-field="counts_toward_staffing" aria-label="必要人数" ${shift.counts_toward_staffing ? "checked" : ""}></td>
          <td><input type="checkbox" data-shift-field="requires_one_staffing" aria-label="1名必須" ${shift.requires_one_staffing ? "checked" : ""}></td>
          <td><input type="checkbox" data-shift-field="allow_without_staffing_rule" aria-label="自動配置" ${shift.allow_without_staffing_rule ? "checked" : ""}></td>
          <td><input type="checkbox" data-shift-field="request_only" aria-label="希望のみ" ${shift.request_only ? "checked" : ""}></td>
          <td><input type="checkbox" data-shift-field="part_time_only" aria-label="パートのみ" ${shift.part_time_only ? "checked" : ""}></td>
          <td><input type="checkbox" data-shift-field="active" aria-label="使用中" ${shift.active ? "checked" : ""}></td>
          ` : this.displayCells(shift)}
        </tr>`;
      })
      .join("");
    this.bindRows();
    this.renderDetail();
  }

  private bindRows(): void {
    byId("shift-table-body")
      .querySelectorAll<HTMLTableRowElement>("[data-shift-id]")
      .forEach((row) => {
        const id = row.dataset.shiftId || "";
        row.addEventListener("click", (event) => {
          const target = event.target as HTMLElement;
          if (target.closest("button,input,select,a")) return;
          this.selectShift(id);
        });
        row.addEventListener("focusin", () => this.selectShift(id, false));
        row.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-shift-field]").forEach((control) => {
          control.addEventListener(control.type === "text" ? "input" : "change", () => {
            const value = control instanceof HTMLInputElement && control.type === "checkbox"
              ? control.checked : control.value;
            this.update(id, { [control.dataset.shiftField!]: value }, false);
            this.selectShift(id, false);
          });
        });
        if (this.sorting) this.bindDragRow(row, id);
      });
  }

  private selectShift(id: string, renderTable = true): void {
    if (this.currentId !== id) {
      this.currentId = id;
    }
    if (renderTable) {
      this.render(this.store?.value || []);
      return;
    }
    this.markCurrentRow();
    this.renderDetail();
  }

  private markCurrentRow(): void {
    byId("shift-table-body")
      .querySelectorAll<HTMLTableRowElement>("[data-shift-id]")
      .forEach((row) => {
        const selected = row.dataset.shiftId === this.currentId;
        row.classList.toggle("is-current", selected);
        row.setAttribute("aria-selected", selected ? "true" : "false");
      });
  }

  private update(id: string, patch: Partial<ShiftType>, render = true): void {
    this.store?.mutate((items) => {
      const shift = items.find((item) => item.id === id);
      if (shift) Object.assign(shift, patch);
    }, render);
    if (!render) byId("shift-dirty").textContent = `未保存 ${this.changedCount()}`;
    if (id !== this.currentId) return;
    if (!this.listEditing) {
      const row = byId("shift-table-body").querySelector(".is-current");
      const shift = this.store?.value.find((item) => item.id === id);
      if (row && shift) {
        row.querySelectorAll("td:not(:first-child)").forEach((cell) => cell.remove());
        row.insertAdjacentHTML("beforeend", this.displayCells(shift));
      }
      return;
    }
    byId("shift-table-body").querySelectorAll<HTMLInputElement | HTMLSelectElement>(
      ".is-current [data-shift-field]"
    ).forEach((control) => {
      const value = patch[control.dataset.shiftField as keyof ShiftType];
      if (value === undefined) return;
      if (control instanceof HTMLInputElement && control.type === "checkbox") control.checked = Boolean(value);
      else if (control.value !== String(value)) control.value = String(value);
    });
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
      this.draggingShiftId = id;
      event.dataTransfer?.setData("text/plain", id);
      if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
      this.paintDragState();
    });
    handle?.addEventListener("dragend", () => this.clearDragState());
    row.addEventListener("dragover", (event) => {
      if (!this.draggingShiftId || this.draggingShiftId === id) return;
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
      const rect = row.getBoundingClientRect();
      this.dragOverShiftId = id;
      this.dropPosition =
        event.clientY < rect.top + rect.height / 2 ? "before" : "after";
      this.paintDragState();
    });
    row.addEventListener("drop", (event) => {
      event.preventDefault();
      const draggingShiftId = this.draggingShiftId;
      const targetShiftId = this.dragOverShiftId;
      const dropPosition = this.dropPosition;
      this.clearDragState(false);
      if (draggingShiftId && targetShiftId) {
        this.applyShiftReorder(draggingShiftId, targetShiftId, dropPosition);
      }
      this.paintDragState();
    });
  }

  private visibleShiftIds(items = this.store?.value || []): string[] {
    return this.filtered(items).map((shift) => shift.id);
  }

  private applyShiftReorder(
    draggingShiftId: string,
    targetShiftId: string,
    dropPosition: DropPosition
  ): void {
    if (!this.store) return;
    const current = this.store.value;
    const reordered = reorderShiftsForVisibleDrop(
      current,
      this.visibleShiftIds(current),
      draggingShiftId,
      targetShiftId,
      dropPosition
    );
    if (reordered === current) return;
    this.store.replace(reordered);
  }

  private moveVisible(id: string, delta: -1 | 1): void {
    const visibleIds = this.visibleShiftIds();
    const index = visibleIds.indexOf(id);
    const targetId = visibleIds[index + delta];
    if (!targetId) return;
    this.applyShiftReorder(id, targetId, delta < 0 ? "before" : "after");
    this.currentId = id;
  }

  private clearDragState(render = true): void {
    this.draggingShiftId = null;
    this.dragOverShiftId = null;
    this.dropPosition = "before";
    if (render) this.render(this.store?.value || []);
  }

  private paintDragState(): void {
    byId("shift-table-body")
      .querySelectorAll<HTMLTableRowElement>("[data-shift-id]")
      .forEach((row) => {
        const id = row.dataset.shiftId || "";
        row.classList.toggle("is-dragging", id === this.draggingShiftId);
        row.classList.toggle(
          "is-drop-before",
          id === this.dragOverShiftId && this.dropPosition === "before"
        );
        row.classList.toggle(
          "is-drop-after",
          id === this.dragOverShiftId && this.dropPosition === "after"
        );
      });
  }

  private renderDetail(): void {
    const shifts = this.store?.value || [];
    const shift = shifts.find((item) => item.id === this.currentId);
    byId("shift-detail-title").textContent = shift
      ? `詳細設定：${shiftDisplay(shift)}`
      : "詳細設定";
    byId("shift-detail-empty").hidden = Boolean(shift);
    byId("shift-detail-fields").hidden = !shift;
    if (!shift) return;

    const textFields: Array<[string, keyof Pick<ShiftType, "code" | "symbol" | "name">]> = [
      ["shift-basic-code", "code"],
      ["shift-basic-symbol", "symbol"],
      ["shift-basic-name", "name"]
    ];
    textFields.forEach(([id, field]) => {
      const input = byId<HTMLInputElement>(id);
      input.value = String(shift[field] || "");
      input.oninput = () =>
        this.update(shift.id, { [field]: input.value } as Partial<ShiftType>, false);
    });

    const categorySelect = byId<HTMLSelectElement>("shift-basic-category");
    categorySelect.innerHTML = optionList(categories, shift.category);
    categorySelect.value = shift.category;
    categorySelect.onchange = () =>
      this.update(shift.id, { category: categorySelect.value } as Partial<ShiftType>, false);

    const floorSelect = byId<HTMLSelectElement>("shift-basic-floor");
    floorSelect.innerHTML = optionList(floors, shift.floor);
    floorSelect.value = shift.floor;
    floorSelect.onchange = () =>
      this.update(shift.id, { floor: floorSelect.value } as Partial<ShiftType>, false);

    const activeSelect = byId<HTMLSelectElement>("shift-basic-active");
    activeSelect.value = String(shift.active);
    activeSelect.onchange = () =>
      this.update(
        shift.id,
        { active: activeSelect.value === "true" } as Partial<ShiftType>,
        false
      );

    const referenceOptions = `<option value="">なし</option>${shifts
      .filter((item) => item.id !== shift.id)
      .sort((a, b) => a.display_order - b.display_order)
      .map(
        (item) =>
          `<option value="${escapeHtml(item.id)}" title="${escapeHtml(
            shiftTitle(item)
          )}">${escapeHtml(shiftDisplay(item))}</option>`
      )
      .join("")}`;
    const referenceFields: Array<[string, keyof ShiftType]> = [
      ["shift-credit", "staffing_credit_shift_id"],
      ["shift-successor1", "successor_day1_id"],
      ["shift-successor2", "successor_day2_id"]
    ];
    referenceFields.forEach(([id, field]) => {
      const select = byId<HTMLSelectElement>(id);
      select.innerHTML = referenceOptions;
      select.value = String(shift[field] || "");
      select.onchange = () =>
        this.update(
          shift.id,
          { [field]: select.value || null } as Partial<ShiftType>,
          false
        );
    });

    const numberFields: Array<[string, keyof Pick<ShiftType, "holiday_units" | "paid_leave_units">]> = [
      ["shift-holiday-units", "holiday_units"],
      ["shift-paid-units", "paid_leave_units"]
    ];
    numberFields.forEach(([id, field]) => {
      const select = byId<HTMLSelectElement>(id);
      select.value = String(shift[field]);
      select.onchange = () =>
        this.update(
          shift.id,
          { [field]: Number(select.value) } as Partial<ShiftType>,
          false
        );
    });

    const checks: Array<[string, keyof Pick<ShiftType,
      | "counts_as_work_day"
      | "counts_toward_staffing"
      | "requires_one_staffing"
      | "allow_without_staffing_rule"
      | "request_only"
      | "part_time_only"
      | "is_night_leader"
    >]> = [
      ["shift-work-day", "counts_as_work_day"],
      ["shift-staffing", "counts_toward_staffing"],
      ["shift-required-one", "requires_one_staffing"],
      ["shift-allow-without-staffing-rule", "allow_without_staffing_rule"],
      ["shift-request-only", "request_only"],
      ["shift-part-time-only", "part_time_only"],
      ["shift-night-leader", "is_night_leader"]
    ];
    checks.forEach(([id, field]) => {
      const input = byId<HTMLInputElement>(id);
      input.checked = Boolean(shift[field]);
      input.onchange = () =>
        this.update(
          shift.id,
          { [field]: input.checked } as Partial<ShiftType>,
          false
        );
    });
  }

  private bindFilters(): void {
    [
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
    ].forEach((id) => {
      const element = byId<HTMLInputElement | HTMLSelectElement>(id);
      for (const eventName of ["input", "change"]) {
        element.addEventListener(eventName, () => {
          persistUi({ filters: { ...this.filters() } });
          this.render(this.store?.value || []);
        });
      }
    });
  }

  private bindActions(): void {
    byId("shift-add").addEventListener("click", () => {
      const id = `new:${crypto.randomUUID()}`;
      const maxOrder = Math.max(0, ...(this.store?.value.map((item) => item.display_order) || []));
      this.currentId = id;
      this.store?.mutate((items) => {
        items.push({
          id,
          code: "",
          name: "新規勤務",
          symbol: "",
          category: "OTHER",
          floor: "NONE",
          active: true,
          display_order: maxOrder + 10,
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
        });
      });
    });
    byId("shift-reset").addEventListener("click", () => this.store?.reset());
    byId("shift-save").addEventListener("click", () => void this.save());
    byId("shift-edit-toggle").addEventListener("click", (event) => {
      this.listEditing = !this.listEditing;
      const button = event.currentTarget as HTMLButtonElement;
      button.setAttribute("aria-pressed", String(this.listEditing));
      button.textContent = this.listEditing ? "一覧編集を終了" : "一覧編集";
      this.render(this.store?.value || []);
    });
    byId("shift-sort-toggle").addEventListener("click", (event) => {
      this.sorting = !this.sorting;
      this.clearDragState(false);
      const button = event.currentTarget as HTMLButtonElement;
      button.setAttribute("aria-pressed", String(this.sorting));
      button.textContent = this.sorting ? "並べ替え中" : "並べ替え";
      this.render(this.store?.value || []);
    });
    document.addEventListener("keydown", (event) => {
      if (this.saving) return;
      if (byId<HTMLElement>("shift-table-body").closest("[data-panel]")?.hasAttribute("hidden")) {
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
      if (!(event.ctrlKey || event.metaKey)) return;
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
    return await this.save();
  }

  private async save(): Promise<boolean> {
    if (!this.store || this.saving) return false;
    setInlineError("shift-error", "");
    const items = this.store.value.map((item) => ({
      ...item,
      id: item.id.startsWith("new:") ? null : item.id,
      client_id: item.id.startsWith("new:") ? item.id : undefined
    }));
    const panel = byId("shift-table-body").closest<HTMLElement>("[data-panel]");
    if (!panel) return false;
    const wasInert = Boolean(panel.inert);
    this.saving = true;
    panel.inert = true;
    try {
      const previousId = this.currentId;
      const result = await api<{
        items: ShiftType[];
        created?: Array<{ client_id: string; id: string }>;
      }>("/api/shift-types/batch", {
        method: "PUT",
        body: JSON.stringify({ items })
      });
      this.options.onShiftsSaved(result.items);
      if (previousId?.startsWith("new:")) {
        this.currentId =
          result.created?.find((item) => item.client_id === previousId)?.id || null;
      } else if (previousId && result.items.some((item) => item.id === previousId)) {
        this.currentId = previousId;
      } else {
        this.currentId = null;
      }
      this.resetStore(result.items);
      showMessage("勤務区分をまとめて保存しました。");
      return true;
    } catch (error) {
      setInlineError(
        "shift-error",
        error instanceof ApiRequestError ? error.message : "勤務区分を保存できませんでした。"
      );
      return false;
    } finally {
      panel.inert = wasInert;
      this.saving = false;
    }
  }
}
