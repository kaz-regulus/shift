import { readFileSync } from "node:fs";
import { expect, it, vi } from "vitest";
import * as requests from "../core/api";
import { unregisterDraft } from "../core/draft";
import { ShiftFeature } from "./shifts";

it("勤務区分の一覧・詳細を同期し保存の成否を返す", async () => {
  document.body.innerHTML = readFileSync("shift_planner/templates/partials/shifts.html", "utf8")
    + '<div id="global-message"></div>';
  const feature = new ShiftFeature({ shifts: () => [], onShiftsSaved: vi.fn() });
  const api = vi.spyOn(requests, "api");
  const input = (selector: string) => document.querySelector<HTMLInputElement>(selector)!;
  try {
    feature.initialize();
    input("#shift-add").click();
    expect(document.querySelector("[data-shift-field]")).toBeNull();
    expect(document.querySelector(".flag-badge.is-active")?.textContent).toBe("使用中");
    input("#shift-edit-toggle").click();
    const symbol = input('[data-shift-field="symbol"]');
    symbol.value = "早";
    symbol.dispatchEvent(new Event("input"));
    expect(input("#shift-basic-symbol").value).toBe("早");
    input("#shift-work-day").click();
    expect(input('[data-shift-field="counts_as_work_day"]').checked).toBe(false);
    input("#shift-edit-toggle").click();
    expect(document.querySelector("[data-shift-field]")).toBeNull();
    expect(document.querySelector("#shift-table-body td:nth-child(2)")?.textContent).toBe("早");
    expect(document.querySelector("#shift-table-body .flag-badge")?.textContent).toBe("無");
    const panel = document.querySelector<HTMLElement>('[data-panel="shifts"]')!;
    api.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({ items: [] });
    const first = feature.savePending();
    expect(panel.inert).toBe(true);
    document.getElementById("shift-save")!.click();
    expect(await feature.savePending()).toBe(false);
    expect(api).toHaveBeenCalledTimes(1);
    expect(await first).toBe(false);
    expect(panel.inert).toBe(false);
    expect(await feature.savePending()).toBe(true);
    expect(panel.inert).toBe(false);
    expect(api).toHaveBeenCalledTimes(2);
  } finally {
    api.mockRestore();
    unregisterDraft("shift-master");
    document.body.innerHTML = "";
  }
});
