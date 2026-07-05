import { afterEach, describe, expect, it, vi } from "vitest";

import {
  dirtyDraftCount,
  dirtyDraftLabels,
  DraftStore,
  hasDirtyDrafts,
  registerDirtyProvider,
  registerDraft,
  resetDirtyDrafts,
  unregisterDirtyProvider,
  unregisterDraft
} from "./draft";

afterEach(() => {
  unregisterDraft("label-test");
  unregisterDirtyProvider("provider-test");
});

describe("DraftStore", () => {
  it("tracks, undoes, redoes and resets changes", () => {
    const store = new DraftStore({ name: "before", enabled: false });
    const listener = vi.fn();
    store.subscribe(listener);

    store.mutate((value) => {
      value.name = "after";
    });
    expect(store.dirty).toBe(true);
    expect(store.canUndo).toBe(true);

    store.undo();
    expect(store.value.name).toBe("before");
    expect(store.canRedo).toBe(true);

    store.redo();
    expect(store.value.name).toBe("after");
    store.reset();
    expect(store.dirty).toBe(false);
    expect(store.value.name).toBe("before");
    expect(listener).toHaveBeenCalled();
  });

  it("updates silently without rerender listeners while still changing state", () => {
    const store = new DraftStore({ name: "before" });
    const listener = vi.fn();
    store.subscribe(listener);
    listener.mockClear();

    store.mutate((value) => {
      value.name = "typing";
    }, false);

    expect(store.value.name).toBe("typing");
    expect(store.dirty).toBe(true);
    expect(listener).not.toHaveBeenCalled();
  });

  it("reports dirty draft labels and provider labels", () => {
    const store = registerDraft(
      "label-test",
      new DraftStore({ enabled: false }),
      "勤務区分"
    );
    let pendingForm = true;
    let resetCalled = false;
    registerDirtyProvider(
      "provider-test",
      "勤務グループ人数",
      () => pendingForm,
      () => {
        resetCalled = true;
        pendingForm = false;
      }
    );

    store.mutate((value) => {
      value.enabled = true;
    });

    expect(hasDirtyDrafts()).toBe(true);
    expect(dirtyDraftCount()).toBe(2);
    expect(dirtyDraftLabels()).toEqual(["勤務区分", "勤務グループ人数"]);

    resetDirtyDrafts();

    expect(resetCalled).toBe(true);
    expect(hasDirtyDrafts()).toBe(false);
  });
});
