import { escapeHtml } from "../core/dom";
import { DraftStore, registerDraft, unregisterDraft } from "../core/draft";

export type GridCell = {
  value: string;
  display: string;
  className?: string;
  title?: string;
  fixed?: boolean;
};

export type GridRow = {
  id: string;
  label: string;
  meta?: string;
};

export type GridColumn = {
  id: string;
  label: string;
  className?: string;
};

export type GridSelection = {
  rowStart: number;
  rowEnd: number;
  columnStart: number;
  columnEnd: number;
};

export type PasteResolution = {
  values: GridCell[][];
  errors: string[];
};

export type GridFocusedCell = {
  rowId: string;
  columnId: string;
};

export type ExcelGridOptions = {
  key: string;
  label?: string;
  container: HTMLElement;
  rows: GridRow[];
  columns: GridColumn[];
  values: Record<string, GridCell>;
  topRowsHtml?: string | (() => string);
  editable?: boolean;
  startEditOnCellClick?: boolean;
  rangeSelectionMode?: boolean;
  highlightCell?: (cell: GridCell, rowId: string, columnId: string) => boolean;
  cellStateClass?: (cell: GridCell, rowId: string, columnId: string) => string;
  isCellEditable?: (rowId: string, columnId: string) => boolean;
  showFixedMark?: boolean;
  resolvePaste?: (
    text: string,
    startRow: number,
    startColumn: number
  ) => Promise<PasteResolution>;
  onStatus?: (status: {
    selected: number;
    dirty: number;
    errors: number;
    errorMessages: string[];
    canUndo: boolean;
    canRedo: boolean;
  }) => void;
  onActivate?: (rowId: string, columnId: string) => void;
  onFocusChange?: (cell: GridFocusedCell | null) => void;
};

const cellKey = (rowId: string, columnId: string): string => `${rowId}:${columnId}`;
const cellCoordinateKey = (row: number, column: number): string => `${row}:${column}`;

export class ExcelGrid {
  private options: ExcelGridOptions;
  private store: DraftStore<Record<string, GridCell>>;
  private anchor = { row: 0, column: 0 };
  private focus = { row: 0, column: 0 };
  private focusInitialized = false;
  private editing: { row: number; column: number; text: string } | null = null;
  private editorPasteInProgress = false;
  private editorPointerInProgress = false;
  private editorPointerProtectionUntil = 0;
  private selectEditorEndOnBind = false;
  private editorSelectionAfterClick: { start: number; end: number } | null = null;
  private selectedCells = new Set<string>();
  private errors: string[] = [];
  private unsubscribe: (() => void) | null = null;

  constructor(options: ExcelGridOptions) {
    this.options = options;
    this.store = registerDraft(
      options.key,
      new DraftStore(options.values),
      options.label || options.key
    );
    this.unsubscribe = this.store.subscribe(() => {
      this.render();
      this.emitStatus();
    });
  }

  destroy(): void {
    this.unsubscribe?.();
    unregisterDraft(this.options.key);
    this.options.container.replaceChildren();
  }

  get values(): Record<string, GridCell> {
    return this.store.value;
  }

  get dirty(): boolean {
    return this.store.dirty;
  }

  focusedCell(): GridFocusedCell | null {
    if (!this.focusInitialized) return null;
    const row = this.options.rows[this.focus.row];
    const column = this.options.columns[this.focus.column];
    if (!row || !column) return null;
    return { rowId: row.id, columnId: column.id };
  }

  commit(values: Record<string, GridCell> = this.store.value): void {
    this.store.commit(values);
  }

  reset(): void {
    this.errors = [];
    this.store.reset();
  }

  undo(): void {
    this.store.undo();
  }

  redo(): void {
    this.store.redo();
  }

  setStartEditOnCellClick(enabled: boolean): void {
    this.options.startEditOnCellClick = enabled;
  }

  setRangeSelectionMode(enabled: boolean): void {
    this.options.rangeSelectionMode = enabled;
    if (enabled) this.options.startEditOnCellClick = false;
    this.selectedCells.clear();
    this.refreshSelection();
  }

  setSelectionValue(
    value: string,
    display: string,
    className = "",
    patch: Partial<GridCell> = {},
    options: { clearSelectionAfterApply?: boolean } = {}
  ): void {
    if (this.options.editable === false) return;
    const selectedCells = this.selectedCellCoordinates();
    if (selectedCells.length === 0) {
      this.errors = [];
      this.emitStatus();
      return;
    }
    this.errors = [];
    this.store.mutate((values) => {
      for (const { row, column } of selectedCells) {
        if (!this.isCellEditable(row, column)) {
          this.errors.push("編集できないセルが選択されています。");
          continue;
        }
        const key = cellKey(this.options.rows[row].id, this.options.columns[column].id);
        values[key] = value
          ? { ...(values[key] || {}), value, display, className, ...patch }
          : { value: "", display: "" };
      }
    });
    if (this.options.rangeSelectionMode && options.clearSelectionAfterApply) {
      this.selectedCells.clear();
      this.refreshSelection();
    }
  }

  changedCells(): Array<{
    rowId: string;
    columnId: string;
    before: GridCell;
    after: GridCell;
  }> {
    const baseline = this.store.baselineValue;
    const current = this.store.value;
    const changes: Array<{
      rowId: string;
      columnId: string;
      before: GridCell;
      after: GridCell;
    }> = [];
    for (const row of this.options.rows) {
      for (const column of this.options.columns) {
        const key = cellKey(row.id, column.id);
        const before = baseline[key] || { value: "", display: "" };
        const after = current[key] || { value: "", display: "" };
        if (JSON.stringify(before) !== JSON.stringify(after)) {
          changes.push({ rowId: row.id, columnId: column.id, before, after });
        }
      }
    }
    return changes;
  }

  private selection(): GridSelection {
    return {
      rowStart: Math.min(this.anchor.row, this.focus.row),
      rowEnd: Math.max(this.anchor.row, this.focus.row),
      columnStart: Math.min(this.anchor.column, this.focus.column),
      columnEnd: Math.max(this.anchor.column, this.focus.column)
    };
  }

  private selectedCellCoordinates(): Array<{ row: number; column: number }> {
    if (this.options.rangeSelectionMode) {
      return [...this.selectedCells]
        .map((key) => {
          const [row, column] = key.split(":").map(Number);
          return { row, column };
        })
        .filter(
          ({ row, column }) =>
            row >= 0 &&
            row < this.options.rows.length &&
            column >= 0 &&
            column < this.options.columns.length
        )
        .sort((a, b) => a.row - b.row || a.column - b.column);
    }
    const selection = this.selection();
    const cells: Array<{ row: number; column: number }> = [];
    for (let row = selection.rowStart; row <= selection.rowEnd; row += 1) {
      for (
        let column = selection.columnStart;
        column <= selection.columnEnd;
        column += 1
      ) {
        cells.push({ row, column });
      }
    }
    return cells;
  }

  private selectedCount(): number {
    if (this.options.rangeSelectionMode) return this.selectedCellCoordinates().length;
    const selection = this.selection();
    return (
      (selection.rowEnd - selection.rowStart + 1) *
      (selection.columnEnd - selection.columnStart + 1)
    );
  }

  private changedCount(): number {
    const baseline = this.store.baselineValue;
    const current = this.store.value;
    const keys = new Set([...Object.keys(baseline), ...Object.keys(current)]);
    return [...keys].filter(
      (key) => JSON.stringify(baseline[key] || null) !== JSON.stringify(current[key] || null)
    ).length;
  }

  private cellDisplayClass(item: GridCell, rowId: string, columnId: string): string {
    if (this.options.highlightCell) return "";
    return item.className || "";
  }

  private cellStateClasses(item: GridCell, rowId: string, columnId: string): string {
    return [
      this.options.highlightCell?.(item, rowId, columnId) ? "is-highlighted" : "",
      this.options.cellStateClass?.(item, rowId, columnId) || ""
    ]
      .filter(Boolean)
      .join(" ");
  }

  private isCellEditable(row: number, column: number): boolean {
    const rowItem = this.options.rows[row];
    const columnItem = this.options.columns[column];
    if (!rowItem || !columnItem) return false;
    return this.options.isCellEditable?.(rowItem.id, columnItem.id) ?? true;
  }

  private emitStatus(): void {
    try {
      this.options.onStatus?.({
        selected: this.selectedCount(),
        dirty: this.changedCount(),
        errors: this.errors.length,
        errorMessages: [...this.errors],
        canUndo: this.store.canUndo,
        canRedo: this.store.canRedo
      });
    } catch (error) {
      console.warn("ExcelGrid status handler failed.", error);
    }
  }

  private setFocusedCell(row: number, column: number): void {
    this.focus = { row, column };
    this.focusInitialized = true;
    this.options.onFocusChange?.(this.focusedCell());
  }

  private render(): void {
    const values = this.store.value;
    const selection = this.selection();
    const topRowsHtml =
      typeof this.options.topRowsHtml === "function"
        ? this.options.topRowsHtml()
        : this.options.topRowsHtml || "";
    this.options.container.innerHTML = `<table class="excel-grid" role="grid" aria-label="勤務グリッド">
      <thead><tr><th class="excel-grid-corner">職員</th>${this.options.columns
        .map(
          (column, columnIndex) =>
            `<th class="${escapeHtml(column.className || "")}" data-grid-column="${columnIndex}">${escapeHtml(column.label)}</th>`
        )
        .join("")}</tr></thead>
      <tbody>${topRowsHtml}${this.options.rows
        .map(
          (row, rowIndex) => `<tr>
            <th><span>${escapeHtml(row.label)}</span>${row.meta ? `<small>${escapeHtml(row.meta)}</small>` : ""}</th>
            ${this.options.columns
              .map((column, columnIndex) => {
                const item = values[cellKey(row.id, column.id)] || {
                  value: "",
                  display: ""
                };
                const selected = this.options.rangeSelectionMode
                  ? this.selectedCells.has(cellCoordinateKey(rowIndex, columnIndex))
                  : rowIndex >= selection.rowStart &&
                    rowIndex <= selection.rowEnd &&
                    columnIndex >= selection.columnStart &&
                    columnIndex <= selection.columnEnd;
                const focused =
                  rowIndex === this.focus.row && columnIndex === this.focus.column;
                const editableCell = this.isCellEditable(rowIndex, columnIndex);
                const editing =
                  editableCell &&
                  this.editing?.row === rowIndex &&
                  this.editing?.column === columnIndex;
                const cellLabel = `${row.label} ${column.label}`;
                const displayClass = this.cellDisplayClass(item, row.id, column.id);
                const stateClass = [
                  selected ? "is-selected" : "",
                  editableCell ? "" : "is-readonly",
                  this.cellStateClasses(item, row.id, column.id)
                ]
                  .filter(Boolean)
                  .join(" ");
                if (editing) {
                  return `<td class="${stateClass}">
                    <input type="text"
                      class="excel-grid-editor ${escapeHtml(displayClass)}"
                      data-grid-editor="true"
                      data-grid-row="${rowIndex}"
                      data-grid-column="${columnIndex}"
                      value="${escapeHtml(this.editing?.text || "")}"
                      aria-label="${escapeHtml(`${cellLabel} 入力中`)}">
                  </td>`;
                }
                return `<td class="${stateClass}">
                  <button type="button"
                    class="excel-grid-cell ${escapeHtml(displayClass)}"
                    data-grid-row="${rowIndex}"
                    data-grid-column="${columnIndex}"
                    data-value="${escapeHtml(item.value)}"
                    tabindex="${focused ? "0" : "-1"}"
                    ${editableCell ? "" : 'aria-disabled="true"'}
                    aria-selected="${selected}"
                    aria-label="${escapeHtml(`${row.label} ${column.label} ${item.display || "空欄"}`)}"
                    title="${escapeHtml(
                      `${item.title || ""}${item.fixed ? " / 手動固定" : ""}`
                    )}">${escapeHtml(item.display)}${
                      item.fixed && this.options.showFixedMark !== false
                        ? '<span class="fixed-mark" aria-hidden="true"></span>'
                        : ""
                    }</button>
                </td>`;
              })
              .join("")}
          </tr>`
        )
        .join("")}</tbody>
    </table>`;
    this.bind();
  }

  private bind(): void {
    this.options.container
      .querySelectorAll<HTMLButtonElement>("[data-grid-row]")
      .forEach((button) => {
        const row = Number(button.dataset.gridRow);
        const column = Number(button.dataset.gridColumn);
        button.addEventListener("click", (event) => {
          if (this.options.rangeSelectionMode) {
            const key = cellCoordinateKey(row, column);
            this.setFocusedCell(row, column);
            if (this.selectedCells.has(key)) {
              this.selectedCells.delete(key);
            } else {
              this.selectedCells.add(key);
            }
            this.refreshSelection();
            this.focusCell();
            return;
          }
          if (!(event as MouseEvent).shiftKey) this.anchor = { row, column };
          this.setFocusedCell(row, column);
          this.refreshSelection();
          this.focusCell();
          if (
            this.options.startEditOnCellClick &&
            !(event as MouseEvent).shiftKey &&
            this.options.editable !== false &&
            this.options.resolvePaste
          ) {
            this.startEditing();
          }
        });
        button.addEventListener("dblclick", () => {
          if (this.options.rangeSelectionMode) {
            this.setFocusedCell(row, column);
            this.selectedCells.delete(cellCoordinateKey(row, column));
            this.refreshSelection();
            this.focusCell();
            return;
          }
          this.options.onActivate?.(
            this.options.rows[row].id,
            this.options.columns[column].id
          );
        });
        button.addEventListener("keydown", (event) => this.onKeyDown(event));
        button.addEventListener("copy", (event) => this.onCopy(event));
        button.addEventListener("paste", (event) => void this.onPaste(event));
      });
    this.options.container
      .querySelectorAll<HTMLInputElement>("[data-grid-editor]")
      .forEach((input) => {
        const row = Number(input.dataset.gridRow);
        const column = Number(input.dataset.gridColumn);
        input.addEventListener("input", () => {
          if (this.editing?.row === row && this.editing?.column === column) {
            this.editing.text = input.value;
          }
        });
        input.addEventListener("keydown", (event) => {
          if (event.isComposing || event.keyCode === 229) return;
          if (event.key === "Enter") {
            event.preventDefault();
            void this.commitEditing([1, 0]);
          } else if (event.key === "Tab") {
            event.preventDefault();
            void this.commitEditing([0, event.shiftKey ? -1 : 1]);
          } else if (event.key === "Escape") {
            event.preventDefault();
            this.cancelEditing();
          }
        });
        input.addEventListener("paste", (event) => {
          void this.onEditorPaste(event, row, column);
        });
        const keepEditorPointerInside = (event: Event) => {
          event.stopPropagation();
          this.editorPointerInProgress = true;
          this.editorPointerProtectionUntil = Date.now() + 200;
          window.setTimeout(() => {
            this.editorPointerInProgress = false;
          }, 0);
        };
        input.addEventListener("pointerdown", keepEditorPointerInside);
        input.addEventListener("mousedown", keepEditorPointerInside);
        input.addEventListener("click", (event) => {
          event.stopPropagation();
          this.editorSelectionAfterClick = {
            start: input.selectionStart ?? input.value.length,
            end: input.selectionEnd ?? input.value.length
          };
        });
        input.addEventListener("blur", () => {
          if (this.editorPasteInProgress) return;
          if (
            this.editorPointerInProgress ||
            Date.now() < this.editorPointerProtectionUntil
          ) {
            window.setTimeout(() => {
              const current = this.editorInput(row, column);
              if (
                current &&
                this.editing?.row === row &&
                this.editing?.column === column
              ) {
                if (document.activeElement !== current) current.focus();
                if (this.editorSelectionAfterClick) {
                  current.setSelectionRange(
                    this.editorSelectionAfterClick.start,
                    this.editorSelectionAfterClick.end
                  );
                  this.editorSelectionAfterClick = null;
                }
              }
            }, 0);
            return;
          }
          if (this.editing?.row === row && this.editing?.column === column) {
            void this.commitEditing();
          }
        });
        input.focus();
        if (this.selectEditorEndOnBind) {
          input.setSelectionRange(input.value.length, input.value.length);
          this.selectEditorEndOnBind = false;
        }
      });
  }

  private onKeyDown(event: KeyboardEvent): void {
    if (this.editing) return;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "z") {
      event.preventDefault();
      event.shiftKey ? this.redo() : this.undo();
      return;
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "y") {
      event.preventDefault();
      this.redo();
      return;
    }
    if (event.key === "Delete" || event.key === "Backspace") {
      event.preventDefault();
      this.setSelectionValue("", "");
      return;
    }
    if (
      this.options.editable !== false &&
      this.options.resolvePaste &&
      event.key.length === 1 &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey
    ) {
      event.preventDefault();
      this.startEditing(event.key);
      return;
    }
    if (
      this.options.editable !== false &&
      this.options.resolvePaste &&
      (event.key === "F2" || event.key === "Process" || event.key === "Unidentified")
    ) {
      event.preventDefault();
      this.startEditing(event.key === "F2" ? undefined : "");
      return;
    }
    const movement: Record<string, [number, number]> = {
      ArrowUp: [-1, 0],
      ArrowDown: [1, 0],
      ArrowLeft: [0, -1],
      ArrowRight: [0, 1],
      Enter: [1, 0],
      Tab: [0, event.shiftKey ? -1 : 1]
    };
    const delta = movement[event.key];
    if (!delta) return;
    event.preventDefault();
    const next = {
      row: Math.max(0, Math.min(this.options.rows.length - 1, this.focus.row + delta[0])),
      column: Math.max(
        0,
        Math.min(this.options.columns.length - 1, this.focus.column + delta[1])
      )
    };
    if (!this.options.rangeSelectionMode && (!event.shiftKey || event.key === "Tab")) {
      this.anchor = next;
    }
    this.setFocusedCell(next.row, next.column);
    this.refreshSelection();
    this.focusCell();
  }

  private moveFocus(delta: [number, number]): void {
    const next = {
      row: Math.max(0, Math.min(this.options.rows.length - 1, this.focus.row + delta[0])),
      column: Math.max(
        0,
        Math.min(this.options.columns.length - 1, this.focus.column + delta[1])
      )
    };
    if (!this.options.rangeSelectionMode) this.anchor = next;
    this.setFocusedCell(next.row, next.column);
    this.refreshSelection();
    this.focusCell();
  }

  private refreshSelection(): void {
    const selection = this.selection();
    this.options.container
      .querySelectorAll<HTMLButtonElement>("[data-grid-row]")
      .forEach((button) => {
        const row = Number(button.dataset.gridRow);
        const column = Number(button.dataset.gridColumn);
        const selected = this.options.rangeSelectionMode
          ? this.selectedCells.has(cellCoordinateKey(row, column))
          : row >= selection.rowStart &&
            row <= selection.rowEnd &&
            column >= selection.columnStart &&
            column <= selection.columnEnd;
        const focused = row === this.focus.row && column === this.focus.column;
        button.closest("td")?.classList.toggle("is-selected", selected);
        button.setAttribute("aria-selected", String(selected));
        button.tabIndex = focused ? 0 : -1;
      });
    this.emitStatus();
  }

  private focusCell(): void {
    this.options.container
      .querySelector<HTMLButtonElement>(
        `[data-grid-row="${this.focus.row}"][data-grid-column="${this.focus.column}"]`
      )
      ?.focus();
  }

  private startEditing(initialText?: string): void {
    if (this.options.editable === false || !this.options.resolvePaste) return;
    if (!this.isCellEditable(this.focus.row, this.focus.column)) {
      this.errors = ["このセルは編集できません。"];
      this.emitStatus();
      return;
    }
    const row = this.options.rows[this.focus.row];
    const column = this.options.columns[this.focus.column];
    const current = this.store.value[cellKey(row.id, column.id)]?.display || "";
    this.errors = [];
    this.editorPointerProtectionUntil = Date.now() + 200;
    this.selectEditorEndOnBind = true;
    this.editorSelectionAfterClick = null;
    this.editing = {
      row: this.focus.row,
      column: this.focus.column,
      text: initialText ?? current
    };
    this.render();
    this.emitStatus();
  }

  private cancelEditing(): void {
    this.editing = null;
    this.render();
    this.focusCell();
  }

  private resolverError(error: unknown): string {
    return error instanceof Error ? error.message : "勤務の入力を解決できませんでした。";
  }

  private editorInput(row: number, column: number): HTMLInputElement | null {
    return this.options.container.querySelector<HTMLInputElement>(
      `[data-grid-editor][data-grid-row="${row}"][data-grid-column="${column}"]`
    );
  }

  private keepEditingWithErrors(
    edit: { row: number; column: number; text: string },
    text: string,
    errors: string[]
  ): void {
    this.errors = errors;
    this.editing = { ...edit, text };
    const input = this.editorInput(edit.row, edit.column);
    if (input && input.value !== text) input.value = text;
    this.emitStatus();
  }

  private async commitEditing(delta?: [number, number]): Promise<void> {
    if (!this.editing || !this.options.resolvePaste) return;
    const edit = { ...this.editing };
    const input = this.editorInput(edit.row, edit.column);
    const text = input?.value ?? edit.text;
    let result: PasteResolution;
    try {
      result = await this.options.resolvePaste(text, edit.row, edit.column);
    } catch (error) {
      this.keepEditingWithErrors(edit, text, [this.resolverError(error)]);
      return;
    }
    if (this.editing?.row !== edit.row || this.editing?.column !== edit.column) return;
    if (result.errors.length) {
      this.keepEditingWithErrors(edit, text, result.errors);
      return;
    }
    this.editing = null;
    if (this.applyResolution(result, edit.row, edit.column) && delta) {
      this.moveFocus(delta);
    }
  }

  private async onEditorPaste(
    event: ClipboardEvent,
    row: number,
    column: number
  ): Promise<void> {
    if (this.options.editable === false || !this.options.resolvePaste) return;
    if (!this.editing || this.editing.row !== row || this.editing.column !== column) return;
    const text = event.clipboardData?.getData("text/plain") || "";
    if (!text) return;
    event.preventDefault();
    const edit = { ...this.editing };
    this.editorPasteInProgress = true;
    try {
      const result = await this.options.resolvePaste(text, edit.row, edit.column);
      if (this.editing?.row !== edit.row || this.editing?.column !== edit.column) return;
      if (result.errors.length) {
        this.keepEditingWithErrors(edit, text, result.errors);
        return;
      }
      this.editing = null;
      if (!this.applyResolution(result, edit.row, edit.column)) {
        this.keepEditingWithErrors(edit, text, this.errors);
      }
    } catch (error) {
      this.keepEditingWithErrors(edit, text, [this.resolverError(error)]);
    } finally {
      this.editorPasteInProgress = false;
    }
  }

  private onCopy(event: ClipboardEvent): void {
    const values = this.store.value;
    if (this.options.rangeSelectionMode) {
      const rows = this.selectedCellCoordinates().map(
        ({ row, column }) =>
          values[cellKey(this.options.rows[row].id, this.options.columns[column].id)]
            ?.display || ""
      );
      event.clipboardData?.setData("text/plain", rows.join("\n"));
      event.preventDefault();
      return;
    }
    const selection = this.selection();
    const rows: string[] = [];
    for (let row = selection.rowStart; row <= selection.rowEnd; row += 1) {
      const columns: string[] = [];
      for (
        let column = selection.columnStart;
        column <= selection.columnEnd;
        column += 1
      ) {
        columns.push(
          values[cellKey(this.options.rows[row].id, this.options.columns[column].id)]
            ?.display || ""
        );
      }
      rows.push(columns.join("\t"));
    }
    event.clipboardData?.setData("text/plain", rows.join("\n"));
    event.preventDefault();
  }

  private async onPaste(event: ClipboardEvent): Promise<void> {
    if (this.options.editable === false || !this.options.resolvePaste) return;
    const text = event.clipboardData?.getData("text/plain") || "";
    if (!text) return;
    event.preventDefault();
    try {
      const result = await this.options.resolvePaste(text, this.focus.row, this.focus.column);
      this.applyResolution(result);
    } catch (error) {
      this.errors = [this.resolverError(error)];
      this.emitStatus();
    }
  }

  private applyResolution(
    result: PasteResolution,
    startRow = this.focus.row,
    startColumn = this.focus.column
  ): boolean {
    this.errors = result.errors;
    if (result.errors.length) {
      this.emitStatus();
      return false;
    }
    const next = this.store.value;
    for (let rowOffset = 0; rowOffset < result.values.length; rowOffset += 1) {
      for (
        let columnOffset = 0;
        columnOffset < result.values[rowOffset].length;
        columnOffset += 1
      ) {
        const row = startRow + rowOffset;
        const column = startColumn + columnOffset;
        if (row >= this.options.rows.length || column >= this.options.columns.length) {
          this.errors = ["貼り付け範囲がグリッド外です"];
          this.emitStatus();
          return false;
        }
        const value = result.values[rowOffset][columnOffset];
        if (!this.isCellEditable(row, column)) {
          if (value.value) {
            this.errors = ["編集できないセルが含まれています。"];
            this.emitStatus();
            return false;
          }
          continue;
        }
        next[cellKey(this.options.rows[row].id, this.options.columns[column].id)] = {
          ...(next[cellKey(this.options.rows[row].id, this.options.columns[column].id)] || {}),
          ...value
        };
      }
    }
    this.store.replace(next);
    return true;
  }
}
