import { api } from "../core/api";
import { dirtyDraftLabels } from "../core/draft";
import { byId, escapeHtml, setInlineError, showMessage } from "../core/dom";
import type { PeriodDetail } from "../core/types";

type OperationsFeatureOptions = {
  currentPeriod: () => PeriodDetail | null;
  onMasterImported: () => Promise<void>;
  onRequestsImported: () => Promise<void>;
};

type SyncSettings = {
  configured: boolean;
  nas_root: string | null;
  data_root: string | null;
  backup_root: string | null;
};

type SyncStatus = {
  configured: boolean;
  state: "idle" | "failed" | "offline";
  remote_snapshot_id: string | null;
  remote_current_updated_at: string | null;
  last_pushed_at: string | null;
  last_pulled_at: string | null;
  last_error: string | null;
  remote_changed: boolean;
  data_root: string | null;
  local_database_path: string | null;
};

type SyncOperationResult = Partial<SyncStatus> & {
  message?: string;
  snapshot_id?: string;
  pushed_at?: string;
  pulled_at?: string;
  remote_changed?: boolean;
};

function reloadAfterSyncPull(): void {
  const url = new URL(window.location.href);
  url.searchParams.set("_syncReload", String(Date.now()));
  window.location.replace(url.toString());
}

function saveInstruction(label: string): string {
  switch (label) {
    case "職員":
      return "職員タブの「まとめて保存」";
    case "勤務区分":
      return "勤務区分タブの「まとめて保存」";
    case "勤務グループ人数":
      return "必要人数タブの保存ボタン";
    case "勤務希望":
      return "シフト作成タブの勤務希望保存";
    case "生成後勤務表":
      return "シフト作成タブの「新版として保存」";
    default:
      return `${label}の保存ボタン`;
  }
}

function formatUnsavedSyncMessage(labels: string[]): string {
  const instructions = labels.map(saveInstruction);
  return `未保存の変更があります: ${labels.join("、")}。${instructions.join("、")}を押してからNASへ保存してください。`;
}

function shortSnapshot(snapshotId: string | null | undefined): string | null {
  return snapshotId ? snapshotId.slice(0, 12) : null;
}

function formatSyncOperationMessage(
  result: SyncOperationResult,
  fallback: string
): string {
  const details: string[] = [];
  const timestamp = result.pushed_at || result.pulled_at;
  if (timestamp) details.push(new Date(timestamp).toLocaleString());
  const snapshot = shortSnapshot(result.snapshot_id || result.remote_snapshot_id);
  if (snapshot) details.push(`スナップショット ${snapshot}`);
  if (result.local_database_path) details.push(`ローカルDB ${result.local_database_path}`);
  return details.length > 0 ? `${result.message || fallback} (${details.join(" / ")})` : result.message || fallback;
}

export class OperationsFeature {
  private options: OperationsFeatureOptions;
  private syncStatusTimer: number | null = null;

  constructor(options: OperationsFeatureOptions) {
    this.options = options;
  }

  private async saveNasRoot(nasRoot: string): Promise<void> {
    await api<SyncSettings>("/api/sync/settings", {
      method: "PUT",
      body: JSON.stringify({ nas_root: nasRoot })
    });
    await this.renderSyncSettings();
    await this.renderSyncStatus();
    showMessage("NASフォルダを保存しました。");
  }

  async initialize(): Promise<void> {
    this.bindExcel();
    this.bindBackup();
    this.bindInitialSettings();
    this.bindSync();
    await this.renderBackups();
    await this.renderInitialSettingsStatus();
    await this.renderSyncSettings();
    await this.renderSyncStatus();
    if (this.syncStatusTimer === null) {
      this.syncStatusTimer = window.setInterval(() => {
        void this.renderSyncStatus();
      }, 5000);
    }
  }

  private bindExcel(): void {
    const masterImportForm = document.getElementById("master-import-form") as HTMLFormElement | null;
    const masterFile = document.getElementById("master-file") as HTMLInputElement | null;
    const masterButton = document.getElementById("master-import-button") as HTMLButtonElement | null;
    const importMaster = async () => {
      if (!masterImportForm || !masterFile?.files?.length) return;
      setInlineError("master-import-error", "");
      if (masterButton) masterButton.disabled = true;
      try {
        await api<{ employees: number }>("/api/excel/master-import", {
          method: "POST",
          body: new FormData(masterImportForm)
        });
        await this.options.onMasterImported();
        masterImportForm.reset();
        showMessage("マスターExcelを取り込みました。");
      } catch (error) {
        setInlineError(
          "master-import-error",
          error instanceof Error ? error.message : "取り込めませんでした。"
        );
      } finally {
        if (masterFile) masterFile.value = "";
        if (masterButton) masterButton.disabled = false;
      }
    };
    masterButton?.addEventListener("click", () => {
      setInlineError("master-import-error", "");
      masterFile?.click();
    });
    masterFile?.addEventListener("change", () => {
      void importMaster();
    });
    masterImportForm?.addEventListener("submit", (event) => {
      event.preventDefault();
      void importMaster();
    });

    const requestImportForm = document.getElementById("request-import-form") as HTMLFormElement | null;
    const requestFile = document.getElementById("request-file") as HTMLInputElement | null;
    const requestButton = document.getElementById("request-import-button") as HTMLButtonElement | null;
    const importRequests = async () => {
      if (!requestImportForm || !requestFile?.files?.length) return;
      const period = this.options.currentPeriod();
      if (!period) {
        setInlineError("request-import-error", "対象期間を選択してください。");
        requestFile.value = "";
        return;
      }
      setInlineError("request-import-error", "");
      if (requestButton) requestButton.disabled = true;
      try {
        await api(`/api/periods/${period.id}/excel/request-import`, {
          method: "POST",
          body: new FormData(requestImportForm)
        });
        await this.options.onRequestsImported();
        requestImportForm.reset();
        showMessage("希望Excelを全件置換で取り込みました。");
      } catch (error) {
        setInlineError(
          "request-import-error",
          error instanceof Error ? error.message : "取り込めませんでした。"
        );
      } finally {
        if (requestFile) requestFile.value = "";
        if (requestButton) requestButton.disabled = false;
      }
    };
    requestButton?.addEventListener("click", () => {
      setInlineError("request-import-error", "");
      requestFile?.click();
    });
    requestFile?.addEventListener("change", () => {
      void importRequests();
    });
    requestImportForm?.addEventListener("submit", (event) => {
      event.preventDefault();
      void importRequests();
    });
  }

  private bindBackup(): void {
    byId("create-backup").addEventListener("click", () => {
      void api("/api/backup", { method: "POST" })
        .then(async () => {
          showMessage("バックアップを作成しました。");
          await this.renderBackups();
        })
        .catch((error) =>
          showMessage(
            error instanceof Error ? error.message : "バックアップを作成できませんでした。",
            "error"
          )
        );
    });
    byId("restore-cancel").addEventListener("click", () =>
      byId<HTMLDialogElement>("restore-dialog").close()
    );
    byId<HTMLFormElement>("restore-form").addEventListener("submit", (event) => {
      event.preventDefault();
      const name = byId<HTMLInputElement>("restore-name").value;
      void api("/api/restore", {
        method: "POST",
        body: JSON.stringify({ name })
      })
        .then(() => window.location.reload())
        .catch((error) =>
          setInlineError(
            "restore-error",
            error instanceof Error ? error.message : "復元できませんでした。"
          )
        );
    });
  }

  private async renderBackups(): Promise<void> {
    const backups = await api<Array<{ name: string; size: number }>>("/api/backups");
    const container = byId("backup-list");
    container.innerHTML = backups.length
      ? `<ul class="space-y-2">${backups
          .map(
            (backup) => `<li class="flex items-center justify-between gap-3 rounded border border-slate-200 px-3 py-2">
              <span><strong>${escapeHtml(backup.name)}</strong><small class="ml-2 text-slate-500">${Math.ceil(
                backup.size / 1024
              )} KB</small></span>
              <button type="button" class="button-secondary min-h-8 px-2" data-restore="${escapeHtml(
                backup.name
              )}">復元</button>
            </li>`
          )
          .join("")}</ul>`
      : "<p>バックアップはありません。</p>";
    container.querySelectorAll<HTMLButtonElement>("[data-restore]").forEach((button) => {
      button.addEventListener("click", () => {
        byId<HTMLInputElement>("restore-name").value = button.dataset.restore || "";
        byId<HTMLDialogElement>("restore-dialog").showModal();
        byId("restore-cancel").focus();
      });
    });
  }

  private bindInitialSettings(): void {
    const restoreButton = document.getElementById("restore-initial-settings");
    if (!restoreButton) return;
    restoreButton.addEventListener("click", () => {
      if (
        !window.confirm(
          "職員・勤務区分・必須人数・希望・生成版を全置換します。削除前バックアップ作成後に実行します。続行しますか？"
        )
      ) {
        return;
      }
      setInlineError("initial-settings-error", "");
      void api<{ backup_name?: string }>("/api/settings/restore-initial", {
        method: "POST"
      })
        .then(async (result) => {
          await this.options.onMasterImported();
          await this.renderBackups();
          await this.renderInitialSettingsStatus();
          showMessage(
            `初期設定へ復元しました。削除前バックアップ: ${result.backup_name || "作成済み"}`
          );
        })
        .catch((error) =>
          setInlineError(
            "initial-settings-error",
            error instanceof Error ? error.message : "初期設定へ復元できませんでした。"
          )
        );
    });
  }

  private async renderInitialSettingsStatus(): Promise<void> {
    const pathElement = document.getElementById("initial-settings-path");
    const stateElement = document.getElementById("initial-settings-state");
    const restoreButton = document.getElementById(
      "restore-initial-settings"
    ) as HTMLButtonElement | null;
    if (!pathElement || !stateElement || !restoreButton) return;
    try {
      const status = await api<{
        exists: boolean;
        path: string | null;
        valid?: boolean;
        error?: string;
        employees?: number;
        shifts?: number;
      }>("/api/initial-settings/status");
      pathElement.textContent = status.path || "未設定";
      stateElement.textContent = status.exists
        ? status.valid
          ? `使用可能（職員 ${status.employees || 0} / 勤務区分 ${status.shifts || 0}）`
          : `形式エラー: ${status.error || "不明"}`
        : "ファイルが見つかりません";
      restoreButton.disabled = !status.exists || !status.valid;
    } catch (error) {
      stateElement.textContent = "確認できませんでした";
      restoreButton.disabled = true;
      if (document.getElementById("initial-settings-error")) {
        setInlineError(
          "initial-settings-error",
          error instanceof Error ? error.message : "初期設定の状態を確認できませんでした。"
        );
      }
    }
  }

  private bindSync(): void {
    byId("sync-save-path").addEventListener("click", () => {
      setInlineError("sync-settings-error", "");
      const input = byId<HTMLInputElement>("sync-nas-root-input");
      const button = byId<HTMLButtonElement>("sync-save-path");
      const nasRoot = input.value.trim();
      if (!nasRoot) {
        setInlineError("sync-settings-error", "NASパスを入力してください。");
        return;
      }
      button.disabled = true;
      button.textContent = "保存中...";
      void this.saveNasRoot(nasRoot)
        .catch((error) =>
          setInlineError(
            "sync-settings-error",
            error instanceof Error ? error.message : "NASパスを保存できませんでした。"
          )
        )
        .finally(() => {
          button.disabled = false;
          button.textContent = "このパスを保存";
        });
    });

    byId("sync-pull").addEventListener("click", () => {
      const button = byId<HTMLButtonElement>("sync-pull");
      button.disabled = true;
      button.textContent = "取得中...";
      void api<SyncOperationResult>("/api/sync/pull", { method: "POST" })
        .then((result) => {
          showMessage(formatSyncOperationMessage(result, "NAS版を取得しました。"));
          reloadAfterSyncPull();
        })
        .catch((error) => {
          showMessage(error instanceof Error ? error.message : "NASから読み込めませんでした。", "error");
          void this.renderSyncStatus();
        })
        .finally(() => {
          button.disabled = false;
          button.textContent = "NASから読込";
        });
    });

    byId("sync-push").addEventListener("click", () => {
      const unsavedLabels = dirtyDraftLabels();
      if (unsavedLabels.length > 0) {
        showMessage(formatUnsavedSyncMessage(unsavedLabels), "error");
        return;
      }
      const button = byId<HTMLButtonElement>("sync-push");
      button.disabled = true;
      button.textContent = "保存中...";
      const push = (force: boolean) =>
        api<SyncOperationResult>("/api/sync/push", {
          method: "POST",
          body: JSON.stringify({ force })
        });
      void push(false)
        .catch((error) => {
          const maybeRemoteChanged =
            typeof error === "object" &&
            error !== null &&
            "payload" in error &&
            Boolean((error as { payload?: { remote_changed?: boolean } }).payload?.remote_changed);
          if (
            maybeRemoteChanged &&
            window.confirm("NAS版が前回読込後に更新されています。上書きしますか？")
          ) {
            return push(true);
          }
          if (maybeRemoteChanged) {
            throw new Error("NASへ保存していません。");
          }
          throw error;
        })
        .then(async (result) => {
          showMessage(formatSyncOperationMessage(result, "NASへ保存しました。"));
          await this.renderSyncStatus();
        })
        .catch((error) =>
          showMessage(error instanceof Error ? error.message : "NASへ保存できませんでした。", "error")
        )
        .finally(() => {
          button.disabled = false;
          button.textContent = "NASへ保存";
          void this.renderSyncStatus();
        });
    });
  }
  private async renderSyncSettings(): Promise<void> {
    try {
      const settings = await api<SyncSettings>("/api/sync/settings");
      byId("sync-current-root").textContent = settings.nas_root || "未設定";
      byId("sync-data-root").textContent = settings.data_root || "未設定";
      const input = document.getElementById("sync-nas-root-input") as HTMLInputElement | null;
      if (input && document.activeElement !== input) input.value = settings.nas_root || "";
    } catch (error) {
      byId("sync-current-root").textContent = "確認できませんでした";
      byId("sync-data-root").textContent = "確認できませんでした";
      setInlineError(
        "sync-settings-error",
        error instanceof Error ? error.message : "NAS同期設定を確認できませんでした。"
      );
    }
  }

  private async renderSyncStatus(): Promise<void> {
    try {
      const status = await api<SyncStatus>("/api/sync/status");
      byId("sync-status").textContent = this.formatSyncStatus(status);
      const localDatabase = document.getElementById("sync-local-database");
      if (localDatabase) localDatabase.textContent = status.local_database_path || "未確認";
      const remoteUpdatedAt = document.getElementById("sync-remote-updated-at");
      if (remoteUpdatedAt) {
        remoteUpdatedAt.textContent = status.remote_current_updated_at
          ? new Date(status.remote_current_updated_at).toLocaleString()
          : "未保存";
      }
      setInlineError("sync-settings-error", status.last_error || "");
    } catch (error) {
      byId("sync-status").textContent = "確認できませんでした";
      setInlineError(
        "sync-settings-error",
        error instanceof Error ? error.message : "NAS同期状態を確認できませんでした。"
      );
    }
  }

  private formatSyncStatus(status: SyncStatus): string {
    if (!status.configured) return "未設定";
    if (status.state === "offline") return "NASへ接続できません";
    if (status.state === "failed") return "NAS同期でエラーがあります";
    if (status.remote_changed) return "NAS版が前回読込後に更新されています";
    const pushed = status.last_pushed_at
      ? `最終保存 ${new Date(status.last_pushed_at).toLocaleString()}`
      : "";
    const pulled = status.last_pulled_at
      ? `最終読込 ${new Date(status.last_pulled_at).toLocaleString()}`
      : "";
    return [pushed, pulled].filter(Boolean).join(" / ") || "NAS同期先を確認済み";
  }
}


