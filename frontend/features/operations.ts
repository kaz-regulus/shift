import { confirmAction } from "../core/confirm";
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
  local_changed: boolean | null;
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
  private started = false;
  private busy = false;
  private checking?: Promise<SyncStatus | null>;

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
    if (this.started) return;
    this.started = true;
    let working = false;
    const begin = () => { working = true; };
    const events = ["pointerdown", "keydown", "input", "click"];
    events.forEach(event => document.addEventListener(event, begin, true));
    this.bindExcel();
    this.bindBackup();
    this.bindInitialSettings();
    this.bindSync();
    await this.renderBackups();
    await this.renderInitialSettingsStatus();
    await this.renderSyncSettings();
    const status = await this.renderSyncStatus();
    events.forEach(event => document.removeEventListener(event, begin, true));
    const anchor = byId("sync-status");
    const saved = () => {
      if (!anchor.isConnected || this.busy) return;
      if (this.checking) void this.checking.then(() => monitor());
      else void this.renderSyncStatus();
    };
    window.addEventListener("shiftplanner:inputs-saved", saved);
    window.addEventListener("shiftplanner:version-saved", saved);
    const monitor = () => {
      if (!anchor.isConnected) return;
      if (!document.hidden && !this.busy) void this.renderSyncStatus();
    };
    window.setInterval(monitor, 300000);
    window.addEventListener("focus", monitor);
    document.addEventListener("visibilitychange", monitor);
    if (!working && !document.hidden && !dirtyDraftLabels().length &&
        status?.configured && status.state === "idle" && status.remote_changed && status.remote_snapshot_id) {
      void this.transfer("pull", status);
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
      const dialog = byId<HTMLDialogElement>("restore-dialog");
      dialog.inert = document.body.inert = true;
      void api("/api/restore", {
        method: "POST",
        body: JSON.stringify({ name })
      })
        .then(() => window.location.reload())
        .catch((error) => {
          dialog.inert = document.body.inert = false;
          setInlineError(
            "restore-error",
            error instanceof Error ? error.message : "復元できませんでした。"
          );
        });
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
    restoreButton.addEventListener("click", async () => {
      if (
        !await confirmAction(
          "職員・勤務区分・必須人数・希望・生成版を全置換します。削除前バックアップ作成後に実行します。続行しますか？", "初期設定へ復元"
        )
      ) {
        return;
      }
      setInlineError("initial-settings-error", "");
      document.body.inert = true;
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
        ).finally(() => { document.body.inert = false; });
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

    for (const action of ["push", "pull"] as const) {
      byId("sync-" + action).addEventListener("click", () => void this.transfer(action));
    }
  }

  private async transfer(action: "push" | "pull", startup?: SyncStatus): Promise<void> {
    if (this.busy) return;
    const pull = action === "pull";
    const blocked = () => {
      const labels = dirtyDraftLabels();
      if (!labels.length) return false;
      showMessage(pull ? "未保存の変更があります: " + labels.join("、") + "。保存後に読み込んでください。"
        : formatUnsavedSyncMessage(labels), "error");
      return true;
    };
    if (blocked()) return;
    this.busy = true;
    const buttons = ["sync-push", "sync-pull", "sync-save-path"].map(id => byId<HTMLButtonElement>(id));
    buttons.forEach(button => button.disabled = true);
    let submitted = false;
    try {
      const status = startup ?? await this.renderSyncStatus();
      if (!status || !status.configured || status.state !== "idle" ||
          status.remote_snapshot_id === undefined || (pull && !status.remote_snapshot_id)) {
        throw new Error("NASの設定と共有データを確認してください。");
      }
      if (blocked()) return;
      if (pull) {
        const warning = status.local_changed === false ? "" : "PCだけに保存した変更が失われる可能性があります。";
        if (!await confirmAction((status.remote_changed ? "NAS版が更新されています。" : "") +
          "NAS版でこのPCのデータを上書きします。" + warning, "NASから読込")) return;
      } else if (status.remote_changed &&
          !await confirmAction("NAS版が変更されています。このPCのデータで上書きしますか？", "NASへ上書き保存")) return;
      if (blocked()) return;
      submitted = true;
      if (pull) document.body.inert = true;
      const result = await api<SyncOperationResult>("/api/sync/" + action, {
        method: "POST",
        body: JSON.stringify({
          expected_remote_snapshot_id: status.remote_snapshot_id,
          ...(!pull && { force: status.remote_changed })
        })
      });
      showMessage(formatSyncOperationMessage(result, pull ? "NAS版を取得しました。" : "NASへ保存しました。"));
      if (pull) reloadAfterSyncPull();
    } catch (error) {
      if (pull && submitted) document.body.inert = false;
      showMessage(error instanceof Error ? error.message : "NAS同期に失敗しました。", "error");
    } finally {
      buttons.forEach(button => button.disabled = false);
      this.busy = false;
      if (submitted) void this.renderSyncStatus();
    }
  }

  private async renderSyncSettings(): Promise<void> {
    try {
      const settings = await api<SyncSettings>("/api/sync/settings");
      byId("sync-current-root").textContent = settings.nas_root || "未設定";
      byId("sync-data-root").textContent = settings.data_root || "未設定";
      const input = document.getElementById("sync-nas-root-input") as HTMLInputElement | null;
      if (input) {
        input.defaultValue = settings.nas_root || "";
        if (document.activeElement !== input) input.value = input.defaultValue;
      }
    } catch (error) {
      byId("sync-current-root").textContent = "確認できませんでした";
      byId("sync-data-root").textContent = "確認できませんでした";
      setInlineError(
        "sync-settings-error",
        error instanceof Error ? error.message : "NAS同期設定を確認できませんでした。"
      );
    }
  }

  private renderSyncStatus(): Promise<SyncStatus | null> {
    return this.checking ??= this.fetchStatus().finally(() => { this.checking = undefined; });
  }

  private indicators(status: SyncStatus | null): void {
    const failed = !status || status.state !== "idle" || !!status.last_error;
    const tone = failed ? "error" : !status.configured || status.remote_changed ||
      status.local_changed !== false ? "warn" : "ok";
    const message = failed ? "NAS確認エラー" : !status.configured ? "NAS未設定" :
      status.remote_changed ? (status.local_changed ? "NAS・PC双方に変更あり" : "NAS版に変更あり") :
      status.local_changed ? "PC版に変更あり" : status.local_changed === false ? "NAS同期済み" : "NAS同期未確認";
    const chip = document.getElementById("nas-chip");
    if (chip) chip.dataset.tone = tone;
    for (const id of ["nas-chip", "nas-warning-text", "dashboard-nas", "sync-checked"]) {
      const node = document.getElementById(id);
      if (node) node.textContent = id === "sync-checked" ? new Date().toLocaleString() : message;
    }
    const warning = document.getElementById("nas-warning");
    if (warning) {
      warning.hidden = tone === "ok" || status?.configured === false;
      warning.classList.toggle("hidden", warning.hidden);
    }
  }

  private async fetchStatus(): Promise<SyncStatus | null> {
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
      this.indicators(status);
      return status;
    } catch (error) {
      this.indicators(null);
      byId("sync-status").textContent = "確認できませんでした";
      setInlineError(
        "sync-settings-error",
        error instanceof Error ? error.message : "NAS同期状態を確認できませんでした。"
      );
      return null;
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


