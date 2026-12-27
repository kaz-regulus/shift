// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { beforeEach, expect, it, vi } from "vitest";
import { conditionDiff, ScheduleFeature } from "./schedule";
import { api } from "../core/api";

vi.mock("../core/api", () => ({api: vi.fn()}));

let feature: ScheduleFeature;
beforeEach(() => {
  document.body.innerHTML = readFileSync("shift_planner/templates/partials/schedule.html", "utf8");
  feature = new ScheduleFeature({
    employees: () => [], shifts: () => [], periods: () => [],
    onPeriodChanged: vi.fn(), onVersionChanged: vi.fn(),
    onPeriodCreated: vi.fn(), onPeriodDeleted: vi.fn()
  });
});

it("旧版と差分なしを区別し、変更前後を表示する", () => {
  expect(conditionDiff({condition_changes: null})).toContain("不明");
  expect(conditionDiff({condition_changes: []})).toContain("ありません");
  expect(conditionDiff({condition_changes: [{label:"人数", before:"2", after:"3"}]}))
    .toBe("人数: 2 → 3");
});

it("概要からの切替で表を再生成せずスクロール位置を引き継ぐ", () => {
  const request = document.getElementById("request-grid")!;
  const schedule = document.getElementById("schedule-grid")!;
  request.innerHTML = schedule.innerHTML = "<table></table>";
  feature.selectWorkspace("request");
  request.scrollLeft = 130;
  request.scrollTop = 50;
  feature.selectWorkspace("schedule");
  expect(request.closest("section")!.hidden).toBe(true);
  expect(schedule.closest("section")!.hidden).toBe(false);
  expect([schedule.scrollLeft, schedule.scrollTop]).toEqual([130, 50]);
});

it("新版の入力不備がある場合は希望も読み直さない", async () => {
  expect(await feature.savePending()).toBe(true);
  const saveRequests = vi.fn();
  Object.assign(feature, {
    period: {}, version: {}, requestGrid: {dirty:true}, saveRequests,
    scheduleGrid: {dirty:true, changedCells: () => [{after:{value:""}}]}
  });
  expect(await feature.savePending()).toBe(false);
  expect(saveRequests).not.toHaveBeenCalled();
});

it("職員の順序が異なる表でも同じ職員の同じ日付に移動する", () => {
  feature.selectWorkspace("request");
  feature["gridIds"] = {request: ["a", "b"], schedule: ["b", "a"]};
  document.getElementById("request-grid")!.innerHTML =
    '<table></table><button data-grid-row="1" data-grid-column="5" tabindex="0"></button>';
  const schedule = document.getElementById("schedule-grid")!;
  schedule.innerHTML = '<table></table><button data-grid-row="0" data-grid-column="5"></button>';
  const click = vi.fn();
  schedule.querySelector("button")!.onclick = click;
  feature.selectWorkspace("schedule");
  expect(click).toHaveBeenCalledOnce();
});

it("修正案は全件一致で修正済みになり、一件戻すと解除される", () => {
  const list = document.getElementById("warning-list")!;
  list.innerHTML = "<strong data-repair></strong>";
  const values = {"a:d": {value: ""}, "b:d": {value: "request:OFF"}};
  Object.assign(feature, {
    gridIds: {request: ["a", "b"]}, requestGrid: {values},
    repairs: [[{employee_id:"a", target_date:"d", to_request_type:null},
      {employee_id:"b", target_date:"d", to_request_type:"PAID_LEAVE"}]]
  });
  feature["refreshRepairs"]();
  expect(list.textContent).toBe("");
  values["b:d"].value = "request:PAID_LEAVE";
  feature["refreshRepairs"]();
  expect(list.textContent).toBe("修正済み");
  values["a:d"].value = "request:OFF";
  feature["refreshRepairs"]();
  expect(list.textContent).toBe("");
});

it.each([{solver_status:"UNKNOWN_TIMEOUT"}, {timed_out:true}, {elapsed_seconds:300, max_seconds:300}])(
  "時間切れでは自動診断しない %o", async failure => {
    const diagnoseStructured = vi.fn();
    Object.assign(feature, {period: {id: "p"}, diagnoseStructured});
    vi.mocked(api).mockResolvedValueOnce({period_id:"p", status:"failed", ...failure});
    await feature["pollGenerationJob"]("job");
    expect(diagnoseStructured).not.toHaveBeenCalled();
  }
);

it("生成失敗後は同じ期間を一度だけ自動診断する", async () => {
  const diagnoseStructured = vi.fn();
  Object.assign(feature, {period: {id: "p"}, diagnoseStructured});
  vi.mocked(api).mockResolvedValueOnce({period_id: "p", status: "failed"});
  await feature["pollGenerationJob"]("job");
  expect(diagnoseStructured).toHaveBeenCalledTimes(1);
});

it("再検証では全理由を表示し、前回の診断を消さない", async () => {
  Object.assign(feature, {version: {id: "v"}});
  const result = document.getElementById("warning-list")!;
  result.textContent = "前回の診断";
  vi.mocked(api).mockResolvedValueOnce({
    id: "v", current_rule_errors: ["人数不足", "連勤超過", "希望休", "<固定勤務>"]
  });
  await feature["review"](false);
  const review = document.getElementById("version-review")!;
  expect(Array.from(review.querySelectorAll("li"), li => li.textContent))
    .toEqual(["人数不足", "連勤超過", "希望休", "<固定勤務>"]);
  expect(result.textContent).toBe("前回の診断");
});
