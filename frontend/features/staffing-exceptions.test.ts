import { readFileSync } from "node:fs";
import { afterEach, expect, it, vi } from "vitest";
import * as requests from "../core/api";
import { byId } from "../core/dom";
import { hasDirtyDrafts, resetDirtyDrafts, unregisterDirtyProvider } from "../core/draft";
import { ScheduleFeature } from "./schedule";
import { initializeExceptions } from "./staffing-exceptions";

const period = { id: "a", start_date: "2026-10-16", end_date: "2026-11-15" };
const data = {
  revision: "r1", items: [],
  choices: {
    shifts: [{id: "s", label: "補充", normal: "自動"}],
    groups: [{id: "g", label: "テスト", normal: "最低4名", dates: [period.end_date]}]
  }
};
function setup() {
  document.body.innerHTML = '<div id="global-message"></div>' +
    readFileSync("shift_planner/templates/partials/staffing.html", "utf8");
  let selected = { ...period };
  const api = vi.spyOn(requests, "api").mockResolvedValue(data);
  const feature = initializeExceptions(() => selected, () => false);
  return { api, feature, changePeriod: (id: string) => { selected = {...period, id}; } };
}
function input(id: string, value: string) {
  const field = byId<HTMLInputElement>("ex-" + id);
  field.value = value;
  field.dispatchEvent(new Event(id === "count" ? "input" : "change"));
}
afterEach(() => {
  vi.restoreAllMocks();
  unregisterDirtyProvider("exceptions");
  document.body.replaceChildren();
});

it("月またぎの両端と同日別対象を保存し、無効をnullで送信する", async () => {
  const { api, feature } = setup();
  await feature.load();
  input("date", period.end_date);
  input("kind", "group");
  input("count", "2");
  expect(hasDirtyDrafts()).toBe(true);
  byId("ex-add").click();
  input("kind", "shift");
  input("mode", "off");
  expect(byId<HTMLInputElement>("ex-count").disabled).toBe(true);
  byId("ex-add").click();
  input("date", period.start_date);
  input("count", "1");
  byId("ex-add").click();
  api.mockResolvedValueOnce({...data, revision: "r2"});
  await feature.load();
  expect(byId("ex-list").textContent).toContain("最低2名（減）");
  expect(byId("ex-dirty").textContent).toBe("未保存 3");
  expect(await feature.savePending()).toBe(true);
  const [url, init] = api.mock.calls.at(-1)!;
  expect(url).toBe("/api/periods/a/staffing-exceptions");
  const body = JSON.parse(String(init?.body));
  expect(body.revision).toBe("r2");
  expect(body.items[0].target_date).toBe(period.start_date);
  expect(body.items).toContainEqual({target_date: period.end_date, shift_type_id:"s", group_rule_id:null, count:null});
  expect(hasDirtyDrafts()).toBe(false);
});

it("期間外・0・小数・重複を拒否し、編集・削除と全取消に対応する", async () => {
  const { feature } = setup();
  await feature.load();
  input("date", "2026-10-15");
  input("count", "1");
  byId("ex-add").click();
  input("date", period.start_date);
  for (const n of ["0", "1.5", "10000"]) {
    input("count", n);
    byId("ex-add").click();
  }
  expect(byId("ex-list").children).toHaveLength(0);
  input("count", "1");
  byId("ex-add").click();
  input("count", "2");
  byId("ex-add").click();
  expect(byId("ex-error").textContent).toContain("登録済み");
  byId("ex-cancel").click();
  byId("ex-list").querySelector("button")!.click();
  input("count", "3");
  byId("ex-add").click();
  expect(byId("ex-list").textContent).toContain("3名");
  byId("ex-list").querySelectorAll("button")[1].click();
  expect(hasDirtyDrafts()).toBe(false);
  input("mode", "off");
  byId("ex-add").click();
  byId("ex-reset").click();
  expect(hasDirtyDrafts()).toBe(false);
});

it("9999名は登録でき、再読込で元の例外が変わった場合は上書きを止める", async () => {
  const { api, feature } = setup();
  await feature.load();
  input("count", "9999");
  byId("ex-add").click();
  api.mockResolvedValueOnce({...data, revision: "r2", items: [
    { target_date: period.start_date, shift_type_id: "s", group_rule_id: null, count: 2 }
  ]});
  await feature.load();
  expect(byId("ex-list").textContent).toContain("9999名");
  api.mockClear();
  expect(await feature.savePending()).toBe(false);
  expect(api).not.toHaveBeenCalled();
  expect(hasDirtyDrafts()).toBe(true);
});

it("保存失敗時は下書きを残し、別期間へ送信しない", async () => {
  const { api, feature, changePeriod } = setup();
  await feature.load();
  input("count", "1");
  api.mockRejectedValueOnce(new Error("競合"));
  expect(await feature.savePending()).toBe(false);
  expect(hasDirtyDrafts()).toBe(true);
  expect(byId("ex-list").children).toHaveLength(1);
  changePeriod("b");
  api.mockClear();
  expect(await feature.savePending()).toBe(false);
  expect(api).not.toHaveBeenCalled();
  resetDirtyDrafts();
  expect(hasDirtyDrafts()).toBe(false);
});

it("送信中の破棄や二重保存を防ぎ、失敗後も入力内容を保持する", async () => {
  const { api, feature } = setup();
  await feature.load();
  input("count", "2");
  api.mockRejectedValueOnce(new Error("offline"));
  const saving = feature.savePending();
  resetDirtyDrafts();
  expect(await feature.savePending()).toBe(false);
  expect(await saving).toBe(false);
  expect(byId("ex-list").textContent).toContain("2名");
  expect(hasDirtyDrafts()).toBe(true);
});

it("旧期間から遅れて届いた候補を無視する", async () => {
  const { api, feature, changePeriod } = setup();
  let resolve!: (value: unknown) => void;
  api.mockReturnValueOnce(new Promise(r => { resolve = r; }));
  const first = feature.load();
  changePeriod("b");
  await feature.load();
  resolve({...data, choices: { shifts: [], groups: [] }});
  await first;
  expect(byId("ex-target").textContent).toBe("補充");
});

it("固定超過は表の下だけに表示し、他の警告と旧版の表示を維持する", () => {
  document.body.innerHTML = '<div id="staffing-warnings"></div><div id="version-review"></div><div id="condition-alert"></div>';
  const fixed = {code: "FIXED_STAFFING_EXCESS", message: "架空職員 <固定>"};
  const view = Object.assign(Object.create(ScheduleFeature.prototype), {
    version: { warnings: [fixed, {message: "別警告"}], staffing_warnings: [fixed] }
  });
  view.renderWarnings();
  expect(byId("staffing-warnings").textContent).toContain(fixed.message);
  expect(byId("version-review").textContent).not.toContain(fixed.message);
  expect(byId("version-review").textContent).toContain("別警告");
  delete view.version.staffing_warnings;
  view.renderWarnings();
  expect(byId("staffing-warnings").hidden).toBe(true);
  expect(byId("version-review").textContent).toContain(fixed.message);
});
