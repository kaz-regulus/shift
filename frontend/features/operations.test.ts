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
  document.body.inert = false;
  document.body.innerHTML = "";
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("operations UI", () => {
  it("monitors without interrupting work and locks the screen during pull", async () => {
    vi.useFakeTimers();
    document.body.innerHTML = [
      "global-message", "create-backup", "restore-cancel", "restore-form", "backup-list",
      "sync-current-root", "sync-data-root", "sync-status", "sync-save-path", "sync-settings-error",
      "sync-push", "sync-pull", "nas-chip", "nas-warning", "generate-status"
    ].map(id => '<div id="' + id + '"></div>').join("");
    const status = { configured: false, state: "idle", remote_changed: false,
      local_changed: false, remote_snapshot_id: "abc" };
    let checks = 0;
    let finish!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url.endsWith("/status")) checks++;
      if (url.endsWith("/pull")) return new Promise<Response>(resolve => { finish = resolve; });
      return Response.json(url.endsWith("/backups") ? [] : status);
    }));
    const feature = new OperationsFeature({
      currentPeriod: () => null, onMasterImported: vi.fn(), onRequestsImported: vi.fn()
    });
    await feature.initialize();
    expect(document.getElementById("nas-warning")?.hidden).toBe(true);
    status.configured = true;
    await vi.advanceTimersByTimeAsync(299999);
    expect(checks).toBe(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(checks).toBe(2);
    expect(document.getElementById("nas-chip")?.dataset.tone).toBe("ok");
    status.remote_changed = true;
    window.dispatchEvent(new Event("focus"));
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(0);
    expect(checks).toBe(3);
    window.dispatchEvent(new Event("shiftplanner:inputs-saved"));
    await vi.advanceTimersByTimeAsync(0);
    expect(checks).toBe(4);
    window.dispatchEvent(new Event("shiftplanner:version-saved"));
    await vi.advanceTimersByTimeAsync(0);
    expect(checks).toBe(5);
    expect(document.querySelector("dialog")).toBeNull();
    document.getElementById("sync-pull")!.click();
    await vi.advanceTimersByTimeAsync(0);
    document.querySelector<HTMLButtonElement>("dialog button")!.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(document.body.inert).toBe(true);
    finish(Response.json({ error: "競合" }, { status: 409 }));
    await vi.advanceTimersByTimeAsync(0);
    expect(document.body.inert).toBe(false);
  });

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
    await vi.waitFor(() => expect(document.querySelector("dialog[aria-label]")).toBeTruthy());
    expect(document.activeElement?.textContent).toBe("キャンセル");
    document.querySelector<HTMLButtonElement>("dialog[aria-label] button")?.click();
    await new Promise((resolve) => window.setTimeout(resolve, 0));

    const pullCall = fetchMock.mock.calls.find(([url]) =>
      String(url).includes("/api/sync/pull")
    );
    expect(JSON.parse(String(pullCall?.[1]?.body))).toEqual({ expected_remote_snapshot_id: "abc" });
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
    document.body.insertAdjacentHTML("beforeend", '<span id="nas-chip"></span><div id="nas-warning" hidden><span id="nas-warning-text"></span></div><span id="dashboard-nas"></span><span id="sync-checked"></span>');
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/sync/push")) {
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
              remote_changed: true,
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
    expect(document.activeElement?.textContent).toBe("キャンセル");
    expect(document.getElementById("nas-chip")?.dataset.tone).toBe("warn");
    expect(document.getElementById("nas-warning")?.hidden).toBe(false);
    expect(document.getElementById("dashboard-nas")?.textContent).toContain("変更");
    expect(document.getElementById("sync-checked")?.textContent).toBeTruthy();
    document.querySelector<HTMLButtonElement>("dialog[aria-label] button:last-child")?.click();
    await new Promise(resolve => setTimeout(resolve, 0));
    window.dispatchEvent(new Event("focus"));
    document.dispatchEvent(new Event("visibilitychange"));
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(document.querySelector("dialog[aria-label]")).toBeNull();
    document.getElementById("sync-push")?.click();
    await vi.waitFor(() => expect(document.querySelector("dialog[aria-label]")).toBeTruthy());
    document.querySelector<HTMLButtonElement>("dialog[aria-label] button")?.click();
    await new Promise(resolve => setTimeout(resolve, 0));
    const pushes = fetchMock.mock.calls.filter(([url]) => String(url).includes("/api/sync/push"));
    expect(pushes).toHaveLength(1);
    expect(JSON.parse(String(pushes[0][1]?.body))).toEqual({ force: true, expected_remote_snapshot_id: "abc" });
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
