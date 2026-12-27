import { readFileSync } from "node:fs";
import { expect, it } from "vitest";

it("警告・診断を両方の表の下に置き、横幅を確保する", () => {
  document.body.innerHTML = readFileSync("shift_planner/templates/partials/schedule.html", "utf8");
  const layout = document.querySelector("#schedule-layout")!;
  expect(layout.children).toHaveLength(2);
  for (const id of ["request-grid", "schedule-grid"]) {
    expect(layout.firstElementChild?.querySelector("#" + id)).toBeTruthy();
  }
  expect(layout.lastElementChild?.id).toBe("schedule-results");
  const css = readFileSync("frontend/schedule-ui.css", "utf8");
  expect(css.match(/grid-template-columns:[^;]+/g)).toEqual(["grid-template-columns: minmax(0, 1fr)"]);
});
