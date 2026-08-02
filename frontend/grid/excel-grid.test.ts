import { readFileSync } from "node:fs";

import { afterEach, describe, expect, it, vi } from "vitest";

import { ExcelGrid } from "./excel-grid";

afterEach(() => {
  document.body.replaceChildren();
});

function pasteEvent(text: string): Event {
  const event = new Event("paste", { bubbles: true, cancelable: true });
  Object.defineProperty(event, "clipboardData", {
    value: { getData: vi.fn(() => text) }
  });
  return event;
}

describe("ExcelGrid", () => {
  it("supports rectangular selection, bulk edit, undo and redo", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "test-grid",
      container,
      rows: [
        { id: "e1", label: "職員A" },
        { id: "e2", label: "職員B" }
      ],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {},
      onStatus
    });
    const cells = container.querySelectorAll<HTMLButtonElement>("[data-grid-row]");

    cells[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    cells[3].dispatchEvent(
      new MouseEvent("click", { bubbles: true, shiftKey: true })
    );
    grid.setSelectionValue("rest", "休", "shift-REST");

    expect(grid.changedCells()).toHaveLength(4);
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(4);
    grid.undo();
    expect(grid.changedCells()).toHaveLength(0);
    grid.redo();
    expect(grid.changedCells()).toHaveLength(4);
    grid.destroy();
  });

  it("moves focus with arrow keys without rebuilding the table", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const grid = new ExcelGrid({
      key: "keyboard-grid",
      container,
      rows: [{ id: "e1", label: "職員A" }],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {}
    });
    const table = container.querySelector("table");
    const first = container.querySelector<HTMLButtonElement>(
      '[data-grid-row="0"][data-grid-column="0"]'
    );
    first?.focus();
    first?.dispatchEvent(
      new KeyboardEvent("keydown", { bubbles: true, key: "ArrowRight" })
    );

    expect(container.querySelector("table")).toBe(table);
    expect(document.activeElement?.getAttribute("data-grid-column")).toBe("1");
    grid.destroy();
  });

  it("exposes the focused cell after click and keyboard movement", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onFocusChange = vi.fn();
    const grid = new ExcelGrid({
      key: "focused-cell-grid",
      container,
      rows: [
        { id: "e1", label: "職員A" },
        { id: "e2", label: "職員B" }
      ],
      columns: [
        { id: "2026-07-16", label: "7/16" },
        { id: "2026-07-17", label: "7/17" }
      ],
      values: {},
      onFocusChange
    });
    const first = container.querySelector<HTMLButtonElement>(
      '[data-grid-row="0"][data-grid-column="0"]'
    );

    expect(grid.focusedCell()).toBeNull();
    first?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(grid.focusedCell()).toEqual({ rowId: "e1", columnId: "2026-07-16" });
    first?.dispatchEvent(
      new KeyboardEvent("keydown", { bubbles: true, key: "ArrowRight" })
    );

    expect(grid.focusedCell()).toEqual({ rowId: "e1", columnId: "2026-07-17" });
    expect(onFocusChange).toHaveBeenLastCalledWith({
      rowId: "e1",
      columnId: "2026-07-17"
    });
    grid.destroy();
  });

  it("commits multi-character text input through the paste resolver", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const resolvePaste = vi.fn(async (text: string) => ({
      values: [[{ value: "early-rest", display: text, className: "shift-EARLY" }]],
      errors: []
    }));
    const grid = new ExcelGrid({
      key: "text-edit-grid",
      container,
      rows: [
        { id: "e1", label: "職員A" },
        { id: "e2", label: "職員B" }
      ],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      resolvePaste
    });

    const first = container.querySelector<HTMLButtonElement>(
      '[data-grid-row="0"][data-grid-column="0"]'
    );
    first?.focus();
    first?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "早" }));
    const editor = container.querySelector<HTMLInputElement>("[data-grid-editor]");
    expect(editor?.value).toBe("早");

    editor!.value = "早/休";
    editor!.dispatchEvent(new Event("input", { bubbles: true }));
    editor!.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "Enter" }));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(resolvePaste).toHaveBeenCalledWith("早/休", 0, 0);
    expect(grid.changedCells()[0].after.display).toBe("早/休");
    expect(document.activeElement?.getAttribute("data-grid-row")).toBe("1");
    grid.destroy();
  });

  it("pastes into an open editor through the paste resolver", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const resolvePaste = vi.fn(async (text: string) => ({
      values: [[{ value: "early", display: text, className: "shift-EARLY" }]],
      errors: []
    }));
    const grid = new ExcelGrid({
      key: "editor-paste-grid",
      container,
      rows: [{ id: "e1", label: "Employee A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      startEditOnCellClick: true,
      resolvePaste
    });
    const first = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    first!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    const editor = container.querySelector<HTMLInputElement>("[data-grid-editor]");
    editor!.dispatchEvent(pasteEvent("early"));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(resolvePaste).toHaveBeenCalledWith("early", 0, 0);
    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")).toBeNull();
    expect(grid.changedCells()[0].after.display).toBe("early");
    grid.destroy();
  });

  it("expands TSV pasted into an open editor from the edited cell", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const resolvePaste = vi.fn(async () => ({
      values: [
        [
          { value: "early", display: "early" },
          { value: "rest", display: "rest" }
        ],
        [
          { value: "paid", display: "paid" },
          { value: "trip", display: "trip" }
        ]
      ],
      errors: []
    }));
    const grid = new ExcelGrid({
      key: "editor-tsv-paste-grid",
      container,
      rows: [
        { id: "e1", label: "Employee A" },
        { id: "e2", label: "Employee B" }
      ],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {},
      startEditOnCellClick: true,
      resolvePaste
    });
    const first = container.querySelector<HTMLButtonElement>(
      '[data-grid-row="0"][data-grid-column="0"]'
    );

    first!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    container
      .querySelector<HTMLInputElement>("[data-grid-editor]")!
      .dispatchEvent(pasteEvent("early\trest\npaid\ttrip"));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(resolvePaste).toHaveBeenCalledWith("early\trest\npaid\ttrip", 0, 0);
    expect(grid.changedCells().map((change) => `${change.rowId}:${change.columnId}`)).toEqual([
      "e1:d1",
      "e1:d2",
      "e2:d1",
      "e2:d2"
    ]);
    grid.destroy();
  });

  it("keeps the editor open when pasted text cannot be resolved", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "editor-paste-error-grid",
      container,
      rows: [{ id: "e1", label: "Employee A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      startEditOnCellClick: true,
      resolvePaste: async () => ({
        values: [[{ value: "", display: "unknown" }]],
        errors: ["unknown value"]
      }),
      onStatus
    });
    const first = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    first!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    container
      .querySelector<HTMLInputElement>("[data-grid-editor]")!
      .dispatchEvent(pasteEvent("unknown"));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")?.value).toBe(
      "unknown"
    );
    expect(grid.changedCells()).toHaveLength(0);
    expect(onStatus.mock.calls.at(-1)?.[0].errors).toBe(1);
    grid.destroy();
  });

  it("cancels text editing with Escape without changing the draft", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const resolvePaste = vi.fn(async () => ({ values: [], errors: [] }));
    const grid = new ExcelGrid({
      key: "text-edit-cancel-grid",
      container,
      rows: [{ id: "e1", label: "職員A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      resolvePaste
    });
    const first = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    first?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "出" }));
    const editor = container.querySelector<HTMLInputElement>("[data-grid-editor]");
    editor?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "Escape" }));

    expect(resolvePaste).not.toHaveBeenCalled();
    expect(container.querySelector("[data-grid-editor]")).toBeNull();
    expect(grid.changedCells()).toHaveLength(0);
    grid.destroy();
  });

  it("keeps the editor open when text cannot be resolved", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const resolvePaste = vi.fn(async () => ({
      values: [[{ value: "", display: "不明" }]],
      errors: ["不明です"]
    }));
    const grid = new ExcelGrid({
      key: "text-edit-error-grid",
      container,
      rows: [{ id: "e1", label: "職員A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      resolvePaste,
      onStatus
    });
    const first = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    first?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "不" }));
    const editor = container.querySelector<HTMLInputElement>("[data-grid-editor]");
    editor!.value = "不明";
    editor!.dispatchEvent(new Event("input", { bubbles: true }));
    editor!.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "Enter" }));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(resolvePaste).toHaveBeenCalledTimes(1);
    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")?.value).toBe("不明");
    expect(grid.changedCells()).toHaveLength(0);
    expect(onStatus.mock.calls.at(-1)?.[0].errors).toBe(1);
    grid.destroy();
  });

  it("keeps the editor open when the resolver throws", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "text-edit-throw-grid",
      container,
      rows: [{ id: "e1", label: "Employee A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      resolvePaste: async () => {
        throw new Error("unknown shift");
      },
      onStatus
    });
    const first = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    first?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "x" }));
    const editor = container.querySelector<HTMLInputElement>("[data-grid-editor]");
    editor!.value = "unknown";
    editor!.dispatchEvent(new Event("input", { bubbles: true }));
    editor!.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "Enter" }));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")?.value).toBe("unknown");
    expect(grid.changedCells()).toHaveLength(0);
    expect(onStatus.mock.calls.at(-1)?.[0].errors).toBe(1);
    expect(onStatus.mock.calls.at(-1)?.[0].errorMessages).toEqual(["unknown shift"]);
    grid.destroy();
  });

  it("does not throw when the status callback fails during an input error", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const grid = new ExcelGrid({
      key: "status-throw-grid",
      container,
      rows: [{ id: "e1", label: "Employee A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      resolvePaste: async () => ({
        values: [[{ value: "", display: "unknown" }]],
        errors: ["unknown value"]
      }),
      onStatus: () => {
        throw new Error("missing status element");
      }
    });
    const first = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    first?.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "x" }));
    const editor = container.querySelector<HTMLInputElement>("[data-grid-editor]");
    editor!.value = "unknown";
    editor!.dispatchEvent(new Event("input", { bubbles: true }));
    editor!.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "Enter" }));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")?.value).toBe("unknown");
    expect(grid.changedCells()).toHaveLength(0);
    expect(warn).toHaveBeenCalled();
    grid.destroy();
    warn.mockRestore();
  });

  it("reports paste resolver exceptions without throwing globally", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "paste-throw-grid",
      container,
      rows: [{ id: "e1", label: "Employee A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      resolvePaste: async () => {
        throw new Error("unknown shift");
      },
      onStatus
    });

    container
      .querySelector<HTMLButtonElement>("[data-grid-row]")!
      .dispatchEvent(pasteEvent("unknown"));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(grid.changedCells()).toHaveLength(0);
    expect(onStatus.mock.calls.at(-1)?.[0].errors).toBe(1);
    expect(onStatus.mock.calls.at(-1)?.[0].errorMessages).toEqual(["unknown shift"]);
    grid.destroy();
  });

  it("opens direct text editing when the cell body is clicked", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const grid = new ExcelGrid({
      key: "click-edit-grid",
      container,
      rows: [{ id: "e1", label: "職員A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      startEditOnCellClick: true,
      resolvePaste: async () => ({ values: [], errors: [] })
    });
    const button = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    button!.dispatchEvent(new MouseEvent("click", { bubbles: true }));

    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")).not.toBeNull();
    grid.destroy();
  });

  it("keeps editing when the open editor is clicked for caret movement", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const resolvePaste = vi.fn(async (text: string) => ({
      values: [[{ value: text, display: text }]],
      errors: []
    }));
    const grid = new ExcelGrid({
      key: "editor-caret-click-grid",
      container,
      rows: [{ id: "e1", label: "職員A" }],
      columns: [{ id: "d1", label: "1" }],
      values: { "e1:d1": { value: "shift:4day", display: "4△" } },
      startEditOnCellClick: true,
      resolvePaste
    });
    const button = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    button!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    const editor = container.querySelector<HTMLInputElement>("[data-grid-editor]")!;
    expect(editor.selectionStart).toBe(2);
    editor.setSelectionRange(1, 1);
    editor.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    editor.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    editor.dispatchEvent(new FocusEvent("blur", { bubbles: false }));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    const keptEditor = container.querySelector<HTMLInputElement>("[data-grid-editor]");
    expect(keptEditor).not.toBeNull();
    expect(keptEditor?.selectionStart).toBe(1);
    expect(resolvePaste).not.toHaveBeenCalled();

    const activeEditor = container.querySelector<HTMLInputElement>("[data-grid-editor]")!;
    activeEditor.value = "3△";
    activeEditor.dispatchEvent(new Event("input", { bubbles: true }));
    activeEditor.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, key: "Enter" }));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(resolvePaste).toHaveBeenCalledWith("3△", 0, 0);
    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")).toBeNull();
    expect(grid.changedCells()[0].after.display).toBe("3△");
    grid.destroy();
  });

  it("can switch click editing off for multiple selection mode", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const grid = new ExcelGrid({
      key: "range-mode-grid",
      container,
      rows: [{ id: "e1", label: "職員A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      startEditOnCellClick: true,
      resolvePaste: async () => ({ values: [], errors: [] })
    });
    const button = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    grid.setRangeSelectionMode(true);
    button!.dispatchEvent(new MouseEvent("click", { bubbles: true }));

    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")).toBeNull();
    grid.destroy();
  });

  it("toggles non-contiguous cells and bulk edits only selected cells", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "click-range-grid",
      container,
      rows: [
        { id: "e1", label: "職員A" },
        { id: "e2", label: "職員B" }
      ],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {},
      startEditOnCellClick: true,
      rangeSelectionMode: true,
      resolvePaste: async () => ({ values: [], errors: [] }),
      onStatus
    });
    const cells = container.querySelectorAll<HTMLButtonElement>("[data-grid-row]");

    cells[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(1);
    cells[3].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    grid.setSelectionValue("rest", "休", "shift-REST");

    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")).toBeNull();
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(2);
    expect(grid.changedCells().map((change) => `${change.rowId}:${change.columnId}`)).toEqual([
      "e1:d1",
      "e2:d2"
    ]);
    grid.undo();
    expect(grid.changedCells()).toHaveLength(0);
    grid.redo();
    expect(grid.changedCells()).toHaveLength(2);
    grid.destroy();
  });

  it("keeps adding clicked cells in multiple selection mode", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "new-click-range-grid",
      container,
      rows: [
        { id: "e1", label: "職員A" },
        { id: "e2", label: "職員B" }
      ],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {},
      rangeSelectionMode: true,
      resolvePaste: async () => ({ values: [], errors: [] }),
      onStatus
    });
    const cells = container.querySelectorAll<HTMLButtonElement>("[data-grid-row]");

    cells[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    cells[3].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(2);
    cells[2].dispatchEvent(new MouseEvent("click", { bubbles: true }));

    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(3);
    grid.destroy();
  });

  it("clears multiple selection after applying a value when requested", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "clear-after-apply-grid",
      container,
      rows: [
        { id: "e1", label: "Employee A" },
        { id: "e2", label: "Employee B" }
      ],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {},
      rangeSelectionMode: true,
      onStatus
    });
    const cells = container.querySelectorAll<HTMLButtonElement>("[data-grid-row]");

    cells[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    cells[3].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    grid.setSelectionValue("rest", "rest", "shift-REST", {}, { clearSelectionAfterApply: true });

    expect(grid.changedCells().map((change) => `${change.rowId}:${change.columnId}`)).toEqual([
      "e1:d1",
      "e2:d2"
    ]);
    expect(container.querySelectorAll("td.is-selected")).toHaveLength(0);
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(0);
    grid.undo();
    expect(grid.changedCells()).toHaveLength(0);
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(0);
    grid.destroy();
  });

  it("unselects a selected cell when it is clicked again", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "toggle-off-multi-select-grid",
      container,
      rows: [{ id: "e1", label: "閨ｷ蜩｡A" }],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {},
      rangeSelectionMode: true,
      onStatus
    });
    const cells = container.querySelectorAll<HTMLButtonElement>("[data-grid-row]");

    cells[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    cells[1].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(2);
    cells[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));

    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(1);
    grid.setSelectionValue("rest", "rest", "shift-REST");
    expect(grid.changedCells().map((change) => `${change.rowId}:${change.columnId}`)).toEqual([
      "e1:d2"
    ]);
    grid.destroy();
  });

  it("does not change drafts when no cells are selected in multiple selection mode", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "empty-multi-select-grid",
      container,
      rows: [{ id: "e1", label: "閨ｷ蜩｡A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      rangeSelectionMode: true,
      onStatus
    });

    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(0);
    grid.setSelectionValue("rest", "rest", "shift-REST");

    expect(grid.changedCells()).toHaveLength(0);
    expect(onStatus.mock.calls.at(-1)?.[0].dirty).toBe(0);
    grid.destroy();
  });

  it("removes only the double-clicked cell without leaving multiple selection mode", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "double-click-clear-range-grid",
      container,
      rows: [
        { id: "e1", label: "職員A" },
        { id: "e2", label: "職員B" }
      ],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {},
      rangeSelectionMode: true,
      resolvePaste: async () => ({ values: [], errors: [] }),
      onStatus
    });
    const cells = container.querySelectorAll<HTMLButtonElement>("[data-grid-row]");

    cells[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    cells[3].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    cells[1].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(3);
    cells[1].dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(2);
    grid.setSelectionValue("rest", "rest", "shift-REST");
    expect(grid.changedCells().map((change) => `${change.rowId}:${change.columnId}`)).toEqual([
      "e1:d1",
      "e2:d2"
    ]);
    expect(container.querySelector<HTMLInputElement>("[data-grid-editor]")).toBeNull();
    grid.destroy();
  });

  it("uses shift click as another cell toggle in multiple selection mode", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const onStatus = vi.fn();
    const grid = new ExcelGrid({
      key: "shift-click-range-grid",
      container,
      rows: [
        { id: "e1", label: "職員A" },
        { id: "e2", label: "職員B" }
      ],
      columns: [
        { id: "d1", label: "1" },
        { id: "d2", label: "2" }
      ],
      values: {},
      rangeSelectionMode: true,
      resolvePaste: async () => ({ values: [], errors: [] }),
      onStatus
    });
    const cells = container.querySelectorAll<HTMLButtonElement>("[data-grid-row]");

    cells[0].dispatchEvent(new MouseEvent("click", { bubbles: true }));
    cells[3].dispatchEvent(
      new MouseEvent("click", { bubbles: true, shiftKey: true })
    );

    expect(onStatus.mock.calls.at(-1)?.[0].selected).toBe(2);
    grid.destroy();
  });

  it("does not render a cell picker", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const grid = new ExcelGrid({
      key: "no-picker-grid",
      container,
      rows: [{ id: "e1", label: "職員A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {}
    });

    expect(container.querySelector("[data-grid-picker]")).toBeNull();
    grid.destroy();
  });

  it("uses a highlight class instead of shift category colors when requested", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const grid = new ExcelGrid({
      key: "uniform-filled-grid",
      container,
      rows: [
        { id: "e1", label: "Employee A" },
        { id: "e2", label: "Employee B" }
      ],
      columns: [{ id: "d1", label: "1" }],
      values: {
        "e1:d1": { value: "early", display: "早", className: "shift-EARLY" },
        "e2:d1": { value: "", display: "", className: "shift-REST" }
      },
      highlightCell: (_cell, rowId) => rowId === "e1"
    });
    const cells = container.querySelectorAll<HTMLButtonElement>("[data-grid-row]");

    expect(cells[0].closest("td")?.classList.contains("is-highlighted")).toBe(true);
    expect(cells[0].classList.contains("excel-grid-cell-highlight")).toBe(false);
    expect(cells[0].classList.contains("shift-EARLY")).toBe(false);
    expect(cells[1].closest("td")?.classList.contains("is-highlighted")).toBe(false);
    expect(cells[1].classList.contains("shift-REST")).toBe(false);
    grid.destroy();
  });

  it("can add changed state classes and hide fixed markers", () => {
    const container = document.createElement("div");
    document.body.append(container);
    const grid = new ExcelGrid({
      key: "changed-state-grid",
      container,
      rows: [{ id: "e1", label: "Employee A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {
        "e1:d1": { value: "early", display: "早", fixed: true }
      },
      showFixedMark: false,
      cellStateClass: () => "is-changed-from-parent"
    });
    const cell = container.querySelector<HTMLButtonElement>("[data-grid-row]");

    expect(cell?.closest("td")?.classList.contains("is-changed-from-parent")).toBe(
      true
    );
    expect(container.querySelector(".fixed-mark")).toBeNull();
    grid.destroy();
  });

  it("rebuilds dynamic top rows from their latest draft value", () => {
    const container = document.createElement("div");
    document.body.append(container);
    let externalLeader = "Leader A";
    container.addEventListener("input", (event) => {
      const input = event.target;
      if (input instanceof HTMLInputElement && input.dataset.externalLeaderDate) {
        externalLeader = input.value;
      }
    });
    const grid = new ExcelGrid({
      key: "dynamic-top-row-grid",
      container,
      rows: [{ id: "e1", label: "Employee A" }],
      columns: [{ id: "d1", label: "1" }],
      values: {},
      topRowsHtml: () =>
        `<tr><th>External</th><td><input data-external-leader-date="d1" value="${externalLeader}"></td></tr>`,
      startEditOnCellClick: true,
      resolvePaste: async () => ({ values: [], errors: [] })
    });
    const externalInput = container.querySelector<HTMLInputElement>(
      "[data-external-leader-date]"
    );
    if (!externalInput) throw new Error("External leader input was not rendered.");
    externalInput.value = "Leader B";
    externalInput.dispatchEvent(new Event("input", { bubbles: true }));

    container
      .querySelector<HTMLButtonElement>("[data-grid-row]")
      ?.dispatchEvent(new MouseEvent("click", { bubbles: true }));

    expect(
      container.querySelector<HTMLInputElement>("[data-external-leader-date]")?.value
    ).toBe("Leader B");
    grid.destroy();
  });

  it("does not keep picker CSS and uses full-width cell controls", () => {
    const css = readFileSync("frontend/app.css", "utf8");

    expect(css).not.toContain("excel-grid-picker");
    expect(css).not.toContain("excel-grid-cell-wrap");
    expect(css).toContain(".excel-grid-cell");
    expect(css).toContain("@apply relative flex h-9 w-full");
    expect(css).toContain(".excel-grid-editor");
    expect(css).toContain("@apply h-9 w-full");
    expect(css).not.toContain(".excel-grid-cell-highlight");
    expect(css).toContain(".excel-grid td.is-highlighted");
    expect(css).toContain("@apply bg-blue-50");
    expect(css).toContain(".excel-grid td.is-changed-from-parent");
    expect(css).toContain("@apply bg-orange-100");
    expect(css).toContain(".excel-grid td.is-highlighted .excel-grid-cell");
    expect(css).toContain("@apply text-blue-950");
    expect(css).toContain(".external-night-leader-input");
    expect(css).toContain("@apply h-8 w-full");
  });
});
