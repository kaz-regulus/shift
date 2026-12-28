import { afterEach, expect, it } from "vitest";
import { approvalReason, browserActivity } from "./maintenance";

const ready = {
  version: "1.1.0", channel: "preview", busy: false, history: [],
  update: { state: "ready" as const, version: "1.1.1", error: null }
};

afterEach(() => { document.body.innerHTML = ""; });

it("期間未選択や保存済みNASパスは更新を妨げない", () => {
  document.body.innerHTML = `
    <button id="generate-schedule" disabled></button>
    <button id="diagnose-schedule" disabled></button>
    <button id="sync-push"></button><button id="sync-pull"></button>
    <button id="sync-save-path"></button><input id="sync-nas-root-input" value="test">`;
  expect(approvalReason(ready)).toBe("");
  document.querySelector("input")!.value = "changed";
  expect(approvalReason(ready)).toContain("未保存");
});

it("画面の状態が取得できないときと他の処理の実行中は承認不可", () => {
  expect(browserActivity().dirty).toBe(true);
  expect(approvalReason({...ready, busy: true}, {...browserActivity(), dirty: false, busy: false})).not.toBe("");
  expect(approvalReason(null)).not.toBe("");
});
