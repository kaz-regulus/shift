import { byId, escapeHtml } from "../core/dom";
import { shiftDisplay, shiftTitle } from "../core/shift-display";
import type { Employee, ShiftType } from "../core/types";
import type { GridCell, PasteResolution } from "./excel-grid";

type PasteMode = "request" | "schedule";

type AmbiguousCell = {
  key: string;
  row: number;
  column: number;
  token: string;
  employee: Employee;
  candidates: ShiftType[];
};

type ResolverOptions = {
  mode: PasteMode;
  employees: Employee[];
  shifts: ShiftType[];
};

const FULL_TIME_REQUEST_DAY_CODE = "FULL_TIME_REQUEST_DAY";

const requestAliases: Record<string, GridCell> = {
  "休": { value: "request:OFF", display: "休", className: "shift-REST" },
  "公": { value: "request:OFF", display: "休", className: "shift-REST" },
  "有": {
    value: "request:PAID_LEAVE",
    display: "有",
    className: "shift-PAID_LEAVE"
  },
  "有休": {
    value: "request:PAID_LEAVE",
    display: "有",
    className: "shift-PAID_LEAVE"
  },
  "年休": {
    value: "request:PAID_LEAVE",
    display: "有",
    className: "shift-PAID_LEAVE"
  },
  "夜": {
    value: "request:GENERIC_NIGHT",
    display: "夜",
    className: "shift-NIGHT"
  }
};

Object.assign(requestAliases, {
  "休": { value: "request:OFF", display: "休", className: "shift-REST" },
  "休み": { value: "request:OFF", display: "休", className: "shift-REST" },
  "公休": { value: "request:OFF", display: "休", className: "shift-REST" },
  "有": {
    value: "request:PAID_LEAVE",
    display: "有休",
    className: "shift-PAID_LEAVE"
  },
  "有休": {
    value: "request:PAID_LEAVE",
    display: "有休",
    className: "shift-PAID_LEAVE"
  },
  "年休": {
    value: "request:PAID_LEAVE",
    display: "有休",
    className: "shift-PAID_LEAVE"
  },
  "夜": {
    value: "request:GENERIC_NIGHT",
    display: "夜",
    className: "shift-NIGHT"
  }
});

function parseTsv(text: string): string[][] {
  const normalized = text.replace(/\r\n?/g, "\n");
  const rows = normalized.split("\n");
  if (rows.at(-1) === "") rows.pop();
  return rows.map((row) => row.split("\t").map((value) => value.trim()));
}

function shiftCell(shift: ShiftType, mode: PasteMode): GridCell {
  return {
    value: mode === "request" ? `shift:${shift.id}` : shift.id,
    display: shiftDisplay(shift),
    className: `shift-${shift.category}`,
    title: shiftTitle(shift)
  };
}

function isSystemShift(shift: ShiftType): boolean {
  return ["REST", "PAID_LEAVE", "ABSENCE", "POST_NIGHT"].includes(shift.category);
}

function isFullTimeRequestDayShift(shift: ShiftType): boolean {
  return shift.code === FULL_TIME_REQUEST_DAY_CODE || shift.symbol === "○";
}

function belongsToEmployee(
  employee: Employee,
  shift: ShiftType,
  mode: PasteMode
): boolean {
  if (shift.floor === "NONE" || shift.floor === "COMMON") return true;
  if (employee.primary_floor === "COMMON") return true;
  if (shift.floor === employee.primary_floor) return true;
  if (mode === "request") return true;
  return employee.can_cross_floor_support;
}

function isAllowedForEmployee(
  employee: Employee,
  shift: ShiftType,
  mode: PasteMode
): boolean {
  if (isSystemShift(shift)) return true;
  if (shift.part_time_only && employee.employment_type !== "PART_TIME") return false;
  if (isFullTimeRequestDayShift(shift) && employee.employment_type !== "FULL_TIME") {
    return false;
  }
  if (shift.category === "NIGHT") {
    if (!employee.can_work_night) return false;
    if (shift.is_night_leader && !employee.can_be_night_leader) return false;
  }
  return belongsToEmployee(employee, shift, mode);
}

async function chooseAmbiguous(cells: AmbiguousCell[]): Promise<Map<string, ShiftType> | null> {
  if (!cells.length) return new Map();
  const dialog = byId<HTMLDialogElement>("paste-resolution-dialog");
  const form = byId<HTMLFormElement>("paste-resolution-form");
  const list = byId<HTMLDivElement>("paste-resolution-list");
  const cancel = byId<HTMLButtonElement>("paste-resolution-cancel");
  const error = byId<HTMLElement>("paste-resolution-error");
  list.innerHTML = cells
    .map(
      (cell) => `<label class="block text-sm">
        <span class="mb-1 block font-medium">${escapeHtml(
          `${cell.employee.name} / 貼付値「${cell.token}」`
        )}</span>
        <select class="field-input" data-ambiguity="${escapeHtml(cell.key)}" required>
          <option value="">選択してください</option>
          ${cell.candidates
            .map(
              (shift) =>
                `<option value="${escapeHtml(shift.id)}" title="${escapeHtml(
                  shiftTitle(shift)
                )}">${escapeHtml(shiftDisplay(shift))}</option>`
            )
            .join("")}
        </select>
      </label>`
    )
    .join("");
  error.textContent = "";
  error.classList.add("hidden");
  return new Promise((resolve) => {
    const finish = (value: Map<string, ShiftType> | null) => {
      form.removeEventListener("submit", submit);
      cancel.removeEventListener("click", abort);
      dialog.removeEventListener("cancel", onCancel);
      if (dialog.open) dialog.close();
      resolve(value);
    };
    const abort = () => finish(null);
    const onCancel = (event: Event) => {
      event.preventDefault();
      finish(null);
    };
    const submit = (event: SubmitEvent) => {
      event.preventDefault();
      const selected = new Map<string, ShiftType>();
      for (const cell of cells) {
        const select = list.querySelector<HTMLSelectElement>(
          `[data-ambiguity="${CSS.escape(cell.key)}"]`
        );
        const shift = cell.candidates.find((item) => item.id === select?.value);
        if (!shift) {
          error.textContent = "すべての候補を選択してください。";
          error.classList.remove("hidden");
          select?.focus();
          return;
        }
        selected.set(cell.key, shift);
      }
      finish(selected);
    };
    form.addEventListener("submit", submit);
    cancel.addEventListener("click", abort);
    dialog.addEventListener("cancel", onCancel);
    dialog.showModal();
    list.querySelector<HTMLSelectElement>("select")?.focus();
  });
}

export async function resolveShiftPaste(
  text: string,
  startRow: number,
  _startColumn: number,
  options: ResolverOptions
): Promise<PasteResolution> {
  const tokens = parseTsv(text);
  const values: GridCell[][] = [];
  const errors: string[] = [];
  const ambiguous: AmbiguousCell[] = [];

  for (let rowOffset = 0; rowOffset < tokens.length; rowOffset += 1) {
    const employee = options.employees[startRow + rowOffset];
    const outputRow: GridCell[] = [];
    if (!employee) {
      errors.push(`${startRow + rowOffset + 1}行目は職員範囲外です。`);
      values.push(outputRow);
      continue;
    }
    for (let columnOffset = 0; columnOffset < tokens[rowOffset].length; columnOffset += 1) {
      const token = tokens[rowOffset][columnOffset];
      if (!token) {
        outputRow.push({ value: "", display: "" });
        continue;
      }
      const codeMatch = options.shifts.find((shift) => shift.code === token);
      if (codeMatch) {
        if (!isAllowedForEmployee(employee, codeMatch, options.mode)) {
          errors.push(
            `${employee.name} ${columnOffset + 1}列目: 「${token}」はこの職員には入力できません。`
          );
          outputRow.push({ value: "", display: token });
          continue;
        }
        outputRow.push(shiftCell(codeMatch, options.mode));
        continue;
      }
      if (options.mode === "request" && requestAliases[token]) {
        outputRow.push(requestAliases[token]);
        continue;
      }
      const symbolMatches = options.shifts.filter(
        (shift) => shift.active && shift.symbol === token
      );
      const candidates = symbolMatches.filter((shift) =>
        isAllowedForEmployee(employee, shift, options.mode)
      );
      if (candidates.length === 1) {
        outputRow.push(shiftCell(candidates[0], options.mode));
        continue;
      }
      if (candidates.length > 1) {
        const key = `${rowOffset}:${columnOffset}`;
        ambiguous.push({
          key,
          row: rowOffset,
          column: columnOffset,
          token,
          employee,
          candidates
        });
        outputRow.push({ value: "", display: token });
        continue;
      }
      errors.push(
        symbolMatches.length
          ? `${employee.name} ${columnOffset + 1}列目: 「${token}」はこの職員には入力できません。`
          : `${employee.name} ${columnOffset + 1}列目: 「${token}」は登録されていない勤務です。`
      );
      outputRow.push({ value: "", display: token });
    }
    values.push(outputRow);
  }

  if (errors.length) return { values, errors };
  const choices = await chooseAmbiguous(ambiguous);
  if (choices === null) return { values, errors: ["貼り付けをキャンセルしました。"] };
  for (const cell of ambiguous) {
    const shift = choices.get(cell.key);
    if (shift) values[cell.row][cell.column] = shiftCell(shift, options.mode);
  }
  return { values, errors: [] };
}
