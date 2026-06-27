import { beforeEach, describe, expect, it } from "vitest";

import { loadPersistedUi, persistUi, writeUrlState } from "./state";

describe("URL state", () => {
  beforeEach(() => {
    localStorage.clear();
    window.history.replaceState({}, "", "/");
  });

  it("removes deleted period and version IDs from URL and localStorage", () => {
    persistUi({ view: "schedule", periodId: "period-1", versionId: "version-1" });
    window.history.replaceState(
      {},
      "",
      "/?view=schedule&period=period-1&version=version-1"
    );

    writeUrlState(
      { periodId: undefined, versionId: undefined },
      "replace"
    );

    expect(window.location.search).toBe("?view=schedule");
    expect(loadPersistedUi().periodId).toBeUndefined();
    expect(loadPersistedUi().versionId).toBeUndefined();
  });
});
