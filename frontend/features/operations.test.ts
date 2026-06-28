import { afterEach, describe, expect, it, vi } from "vitest";
import { OperationsFeature } from "./operations";

afterEach(() => {
  document.body.innerHTML = "";
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("operations UI", () => {
  it("initializes without hidden Excel import and initial settings controls", async () => {
    vi.spyOn(window, "setInterval").mockReturnValue(
      {} as ReturnType<typeof window.setInterval>
    );
    document.body.innerHTML = `
      <div id="global-message" hidden></div>
      <button id="create-backup" type="button"></button>
      <div id="backup-list"></div>
      <dialog id="restore-dialog">
        <form id="restore-form">
          <input id="restore-name">
          <button id="restore-cancel" type="button"></button>
          <p id="restore-error"></p>
        </form>
      </dialog>
      <dd id="sync-current-root"></dd>
      <dd id="sync-data-root"></dd>
      <dd id="sync-status"></dd>
      <input id="sync-nas-root-input">
      <button id="sync-save-path" type="button"></button>
      <p id="sync-settings-error" class="hidden"></p>
      <button id="sync-acquire" type="button"></button>
      <button id="sync-push" type="button"></button>
      <button id="sync-force-unlock" type="button"></button>
      <div id="sync-conflict" class="hidden"></div>
      <button id="resolve-local" type="button"></button>
      <button id="resolve-nas" type="button"></button>
    `;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const payload = url.includes("/api/backups")
        ? []
        : url.includes("/api/sync/settings")
          ? { configured: false, nas_root: null, data_root: null, backup_root: null }
          : url.includes("/api/sync/status")
            ? {
                configured: false,
                state: "idle",
                last_synced_at: null,
                last_error: null,
                offline_dirty: false
              }
            : {};
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json" }
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    const feature = new OperationsFeature({
      currentPeriod: () => null,
      onMasterImported: vi.fn(),
      onRequestsImported: vi.fn()
    });

    await expect(feature.initialize()).resolves.toBeUndefined();
    expect(fetchMock).not.toHaveBeenCalledWith("/api/initial-settings/status", expect.anything());
  });

  it("sends lowercase choices when resolving NAS conflicts", async () => {
    vi.spyOn(window, "setInterval").mockReturnValue(
      {} as ReturnType<typeof window.setInterval>
    );
    document.body.innerHTML = `
      <div id="global-message" hidden></div>
      <button id="create-backup" type="button"></button>
      <div id="backup-list"></div>
      <dialog id="restore-dialog">
        <form id="restore-form">
          <input id="restore-name">
          <button id="restore-cancel" type="button"></button>
          <p id="restore-error"></p>
        </form>
      </dialog>
      <dd id="sync-current-root"></dd>
      <dd id="sync-data-root"></dd>
      <dd id="sync-status"></dd>
      <input id="sync-nas-root-input">
      <button id="sync-save-path" type="button"></button>
      <p id="sync-settings-error" class="hidden"></p>
      <button id="sync-acquire" type="button"></button>
      <button id="sync-push" type="button"></button>
      <button id="sync-force-unlock" type="button"></button>
      <div id="sync-conflict"></div>
      <button id="resolve-local" type="button"></button>
      <button id="resolve-nas" type="button"></button>
    `;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const payload = url.includes("/api/backups")
        ? []
        : url.includes("/api/sync/settings")
          ? { configured: true, nas_root: "\\\\nas\\share", data_root: "data", backup_root: "backup" }
          : url.includes("/api/sync/status")
            ? {
                configured: true,
                state: "conflict",
                conflict_dir: "C:\\conflict",
                last_synced_at: null,
                last_error: null,
                offline_dirty: false
              }
            : { success: true };
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json" }
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    const feature = new OperationsFeature({
      currentPeriod: () => null,
      onMasterImported: vi.fn(),
      onRequestsImported: vi.fn()
    });
    await feature.initialize();

    document.getElementById("resolve-nas")?.click();
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    const resolveCall = fetchMock.mock.calls.find(([url]) =>
      String(url).includes("/api/sync/resolve-conflict")
    );
    expect(resolveCall).toBeTruthy();
    expect(JSON.parse(String(resolveCall?.[1]?.body))).toMatchObject({
      choice: "nas",
      conflict_dir: "C:\\conflict"
    });
  });
});
