import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DraftStore,
  registerDirtyProvider,
  registerDraft,
  unregisterDirtyProvider,
  unregisterDraft
} from "../core/draft";
import { OperationsFeature } from "./operations";

afterEach(() => {
  unregisterDraft("operations-test-dirty");
  unregisterDirtyProvider("operations-test-provider");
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
      <dd id="sync-local-database"></dd>
      <dd id="sync-remote-updated-at"></dd>
      <dd id="sync-status"></dd>
      <input id="sync-nas-root-input">
      <button id="sync-save-path" type="button"></button>
      <p id="sync-settings-error" class="hidden"></p>
      <button id="sync-pull" type="button"></button>
      <button id="sync-push" type="button"></button>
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
                remote_snapshot_id: null,
                remote_current_updated_at: null,
                last_pushed_at: null,
                last_pulled_at: null,
                last_error: null,
                remote_changed: false,
                data_root: null,
                local_database_path: "local.db"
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

  it("requests the latest shared snapshot from the NAS", async () => {
    vi.spyOn(window, "setInterval").mockReturnValue(
      {} as ReturnType<typeof window.setInterval>
    );
    const reloadMock = vi.fn();
    Object.defineProperty(window, "location", {
      value: { ...window.location, reload: reloadMock },
      writable: true
    });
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
      <dd id="sync-local-database"></dd>
      <dd id="sync-remote-updated-at"></dd>
      <dd id="sync-status"></dd>
      <input id="sync-nas-root-input">
      <button id="sync-save-path" type="button"></button>
      <p id="sync-settings-error" class="hidden"></p>
      <button id="sync-pull" type="button"></button>
      <button id="sync-push" type="button"></button>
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
                state: "idle",
                remote_snapshot_id: "abc",
                remote_current_updated_at: "2026-07-01T12:00:00",
                last_pushed_at: null,
                last_pulled_at: null,
                last_error: null,
                remote_changed: false,
                data_root: "data",
                local_database_path: "local.db"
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

    document.getElementById("sync-pull")?.click();
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    const pullCall = fetchMock.mock.calls.find(([url]) =>
      String(url).includes("/api/sync/pull")
    );
    expect(pullCall).toBeTruthy();
    expect(pullCall?.[1]?.method).toBe("POST");
  });

  it("blocks NAS save when local drafts are unsaved", async () => {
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
      <dd id="sync-local-database"></dd>
      <dd id="sync-remote-updated-at"></dd>
      <dd id="sync-status"></dd>
      <input id="sync-nas-root-input">
      <button id="sync-save-path" type="button"></button>
      <p id="sync-settings-error" class="hidden"></p>
      <button id="sync-pull" type="button"></button>
      <button id="sync-push" type="button"></button>
    `;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const payload = url.includes("/api/backups")
        ? []
        : url.includes("/api/sync/settings")
          ? { configured: true, nas_root: "\\\\nas\\share", data_root: "data", backup_root: "backup" }
          : {
              configured: true,
              state: "idle",
              remote_snapshot_id: "abc",
              remote_current_updated_at: "2026-07-01T12:00:00",
              last_pushed_at: null,
              last_pulled_at: null,
              last_error: null,
              remote_changed: false,
              data_root: "data",
              local_database_path: "local.db"
            };
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json" }
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const draft = registerDraft(
      "operations-test-dirty",
      new DraftStore<{ value: string }>({ value: "saved" }),
      "職員"
    );
    draft.mutate((value) => {
      value.value = "unsaved";
    });

    const feature = new OperationsFeature({
      currentPeriod: () => null,
      onMasterImported: vi.fn(),
      onRequestsImported: vi.fn()
    });
    await feature.initialize();

    document.getElementById("sync-push")?.click();
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(
      fetchMock.mock.calls.some(([url]) => String(url).includes("/api/sync/push"))
    ).toBe(false);
    expect(document.getElementById("global-message")?.textContent).toContain(
      "未保存の変更があります: 職員"
    );
    expect(document.getElementById("global-message")?.textContent).toContain(
      "職員タブの「まとめて保存」"
    );
  });

  it("blocks NAS save when a pending form outside DraftStore is unsaved", async () => {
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
      <dd id="sync-local-database"></dd>
      <dd id="sync-remote-updated-at"></dd>
      <dd id="sync-status"></dd>
      <input id="sync-nas-root-input">
      <button id="sync-save-path" type="button"></button>
      <p id="sync-settings-error" class="hidden"></p>
      <button id="sync-pull" type="button"></button>
      <button id="sync-push" type="button"></button>
    `;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const payload = url.includes("/api/backups")
        ? []
        : url.includes("/api/sync/settings")
          ? { configured: true, nas_root: "\\\\nas\\share", data_root: "data", backup_root: "backup" }
          : {
              configured: true,
              state: "idle",
              remote_snapshot_id: "abc",
              remote_current_updated_at: "2026-07-01T12:00:00",
              last_pushed_at: null,
              last_pulled_at: null,
              last_error: null,
              remote_changed: false,
              data_root: "data",
              local_database_path: "local.db"
            };
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json" }
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    registerDirtyProvider("operations-test-provider", "勤務グループ人数", () => true);

    const feature = new OperationsFeature({
      currentPeriod: () => null,
      onMasterImported: vi.fn(),
      onRequestsImported: vi.fn()
    });
    await feature.initialize();

    document.getElementById("sync-push")?.click();
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    expect(
      fetchMock.mock.calls.some(([url]) => String(url).includes("/api/sync/push"))
    ).toBe(false);
    expect(document.getElementById("global-message")?.textContent).toContain(
      "勤務グループ人数"
    );
  });

  it("confirms before overwriting a changed NAS snapshot", async () => {
    vi.spyOn(window, "setInterval").mockReturnValue(
      {} as ReturnType<typeof window.setInterval>
    );
    const confirmMock = vi.spyOn(window, "confirm").mockReturnValue(true);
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
      <dd id="sync-local-database"></dd>
      <dd id="sync-remote-updated-at"></dd>
      <dd id="sync-status"></dd>
      <input id="sync-nas-root-input">
      <button id="sync-save-path" type="button"></button>
      <p id="sync-settings-error" class="hidden"></p>
      <button id="sync-pull" type="button"></button>
      <button id="sync-push" type="button"></button>
    `;
    let pushCount = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/sync/push")) {
        pushCount += 1;
        if (pushCount === 1) {
          return new Response(
            JSON.stringify({ error: "NAS版が前回読込後に更新されています。", remote_changed: true }),
            { status: 409, headers: { "Content-Type": "application/json" } }
          );
        }
        return new Response(JSON.stringify({ success: true, message: "NASへ保存しました。" }), {
          status: 200,
          headers: { "Content-Type": "application/json" }
        });
      }
      const payload = url.includes("/api/backups")
        ? []
        : url.includes("/api/sync/settings")
          ? { configured: true, nas_root: "\\\\nas\\share", data_root: "data", backup_root: "backup" }
          : {
              configured: true,
              state: "idle",
              remote_snapshot_id: "abc",
              remote_current_updated_at: null,
              last_pushed_at: null,
              last_pulled_at: null,
              last_error: null,
              remote_changed: false,
              data_root: "data",
              local_database_path: "local.db"
            };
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

    document.getElementById("sync-push")?.click();
    await new Promise((resolve) => window.setTimeout(resolve, 0));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    const pushCalls = fetchMock.mock.calls.filter(([url]) =>
      String(url).includes("/api/sync/push")
    );
    expect(confirmMock).toHaveBeenCalledWith(
      "NAS版が前回読込後に更新されています。上書きしますか？"
    );
    expect(pushCalls).toHaveLength(2);
    expect(JSON.parse(String(pushCalls[0][1]?.body))).toEqual({ force: false });
    expect(JSON.parse(String(pushCalls[1][1]?.body))).toEqual({ force: true });
  });

  it("shows snapshot details after NAS save succeeds", async () => {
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
      <dd id="sync-local-database"></dd>
      <dd id="sync-remote-updated-at"></dd>
      <dd id="sync-status"></dd>
      <input id="sync-nas-root-input">
      <button id="sync-save-path" type="button"></button>
      <p id="sync-settings-error" class="hidden"></p>
      <button id="sync-pull" type="button"></button>
      <button id="sync-push" type="button"></button>
    `;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/sync/push")) {
        return new Response(
          JSON.stringify({
            success: true,
            message: "NASへ保存しました。",
            snapshot_id: "abcdef1234567890",
            pushed_at: "2026-07-05T12:34:56",
            local_database_path: "C:\\data\\shift_planner.db"
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      const payload = url.includes("/api/backups")
        ? []
        : url.includes("/api/sync/settings")
          ? { configured: true, nas_root: "\\\\nas\\share", data_root: "data", backup_root: "backup" }
          : {
              configured: true,
              state: "idle",
              remote_snapshot_id: "abc",
              remote_current_updated_at: "2026-07-01T12:00:00",
              last_pushed_at: null,
              last_pulled_at: null,
              last_error: null,
              remote_changed: false,
              data_root: "data",
              local_database_path: "local.db"
            };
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

    document.getElementById("sync-push")?.click();
    await new Promise((resolve) => window.setTimeout(resolve, 0));
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    const message = document.getElementById("global-message")?.textContent || "";
    expect(message).toContain("NASへ保存しました。");
    expect(message).toContain("スナップショット abcdef123456");
    expect(message).toContain("ローカルDB C:\\data\\shift_planner.db");
  });
});
