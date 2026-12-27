// @vitest-environment jsdom
import { beforeEach, afterEach, expect, it, vi } from "vitest";
import { registerDirtyProvider, unregisterDirtyProvider } from "./draft";
import { confirmDiscardDrafts, setDraftSaver } from "./navigation";
import { persistUi, readUrlState, writeUrlState } from "./state";

let dirty = true;
beforeEach(() => {
  dirty = true;
  document.body.innerHTML = `<dialog id="unsaved-dialog"><p id="unsaved-description"></p>
    <button id="unsaved-save"></button><button id="unsaved-discard"></button>
    <button id="unsaved-cancel"></button></dialog>`;
  const dialog = document.querySelector("dialog")!;
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; };
  registerDirtyProvider("nav", "職員", () => dirty, () => { dirty = false; });
});
afterEach(() => {
  unregisterDirtyProvider("nav");
  localStorage.clear();
  history.replaceState({}, "", "/");
});
it.each(["cancel","discard","save","escape","failure"])("移動確認: %s", async action => {
  const save = vi.fn(async () => {
    dirty = action === "failure";
    return !dirty;
  });
  setDraftSaver(save);
  const result = confirmDiscardDrafts();
  expect(document.activeElement?.id).toBe("unsaved-cancel");
  if (action === "escape") document.querySelector("dialog")!.dispatchEvent(new Event("cancel"));
  else document.getElementById("unsaved-" + (action === "failure" ? "save" : action))!.click();
  const moved = action === "save" || action === "discard";
  expect(await result).toBe(moved);
  expect(dirty).toBe(!moved);
  expect(save).toHaveBeenCalledTimes(["failure","save"].includes(action) ? 1 : 0);
});
it("概要から移動しても選択中の期間と版を保持する", () => {
  persistUi({periodId:"one", versionId:"v1"});
  writeUrlState({view:"schedule"});
  expect(readUrlState()).toMatchObject({periodId:"one", versionId:"v1"});
  writeUrlState({periodId:"two", versionId:undefined});
  expect(readUrlState().versionId).toBeUndefined();
});
