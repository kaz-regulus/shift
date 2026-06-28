import { api } from "../core/api";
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
  state: "idle" | "pending" | "syncing" | "failed" | "conflict" | "offline";
  last_synced_at: string | null;
  last_error: string | null;
  conflict_dir?: string | null;
  offline_dirty: boolean;
  last_conflict_at?: string | null;
};

export class OperationsFeature {
  private options: OperationsFeatureOptions;
  private conflictDir: string | null = null;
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
            error instanceof Error ? error.message : "NASフォルダを保存できませんでした。"
          )
        )
        .finally(() => {
          button.disabled = false;
          button.textContent = "このパスを保存";
        });
    });
    byId("sync-acquire").addEventListener("click", () => {
      void api<{ warning?: string; conflict_dir?: string }>("/api/sync/acquire", {
        method: "POST"
      })
        .then((result) => {
          this.conflictDir = result.conflict_dir || null;
          byId("sync-conflict").classList.toggle("hidden", !this.conflictDir);
          showMessage(result.warning || "NAS編集ロックを取得しました。");
          void this.renderSyncStatus();
        })
        .catch((error) => {
          const payload = (error as { payload?: { conflict_dir?: string } }).payload;
          this.conflictDir = payload?.conflict_dir || null;
          byId("sync-conflict").classList.toggle("hidden", !this.conflictDir);
          showMessage(error instanceof Error ? error.message : "ロックを取得できませんでした。", "error");
          void this.renderSyncStatus();
        });
    });
    byId("sync-push").addEventListener("click", () => {
      const button = byId<HTMLButtonElement>("sync-push");
      button.disabled = true;
      button.textContent = "同期中...";
      void api<{ message?: string }>("/api/sync/push", { method: "POST" })
        .then(async (result) => {
          showMessage(result.message || "NASへ同期しました。");
          await this.renderSyncStatus();
        })
        .catch((error) =>
          showMessage(error instanceof Error ? error.message : "同期できませんでした。", "error")
        )
        .finally(() => {
          button.disabled = false;
          button.textContent = "今すぐ同期";
          void this.renderSyncStatus();
        });
    });
    byId("sync-force-unlock").addEventListener("click", () => {
      void api("/api/sync/force-unlock", { method: "POST" })
        .then(() => showMessage("異常ロックを退避しました。"))
        .catch((error) =>
          showMessage(
            error instanceof Error ? error.message : "異常ロックを退避できませんでした。",
            "error"
          )
        );
    });
    [
      ["resolve-local", "local"],
      ["resolve-nas", "nas"]
    ].forEach(([id, choice]) => {
      byId(id).addEventListener("click", () => {
        if (!this.conflictDir) return;
        void api("/api/sync/resolve-conflict", {
          method: "POST",
          body: JSON.stringify({ choice, conflict_dir: this.conflictDir })
        })
          .then(() => {
            this.conflictDir = null;
            byId("sync-conflict").classList.add("hidden");
            showMessage(`${choice === "local" ? "ローカル" : "NAS"}版を採用しました。`);
            void this.renderSyncStatus();
          })
          .catch((error) =>
            showMessage(
              error instanceof Error ? error.message : "競合を解決できませんでした。",
              "error"
            )
          );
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
      if (status.state === "conflict") {
        this.conflictDir = status.conflict_dir || null;
      } else {
        this.conflictDir = null;
      }
      byId("sync-status").textContent = this.formatSyncStatus(status);
      setInlineError("sync-settings-error", status.last_error || "");
      byId("sync-conflict").classList.toggle("hidden", status.state !== "conflict");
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
    const lastSynced = status.last_synced_at
      ? `（最終同期 ${new Date(status.last_synced_at).toLocaleString()}）`
      : "";
    if (status.state === "pending") return "自動同期待機中";
    if (status.state === "syncing") return "同期中";
    if (status.state === "conflict") return "NAS版と競合しています";
    if (status.state === "offline") return "NASへ接続できないため未同期";
    if (status.state === "failed") return "同期に失敗しました";
    if (status.offline_dirty) return "未同期の変更があります";
    return `同期済み${lastSynced}`;
  }
}
