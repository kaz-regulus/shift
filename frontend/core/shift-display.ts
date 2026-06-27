import type { ShiftType } from "./types";

type ShiftDisplaySource = Pick<ShiftType, "symbol" | "name" | "code">;

export function shiftDisplay(shift: Pick<ShiftType, "symbol">): string {
  return shift.symbol;
}

export function shiftTitle(shift: ShiftDisplaySource): string {
  return `${shift.code} ${shift.name} (${shift.symbol})`;
}
