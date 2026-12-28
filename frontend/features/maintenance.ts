import { api, hasPendingWrites } from "../core/api";
import { byId } from "../core/dom";
import { dirtyDraftLabels, notifyDirtyProvidersChanged, registerDirtyProvider } from "../core/draft";
import { confirmAction } from "../core/confirm";

const base = "/api/maintenance/";
const states = {
  idle: "未確認", checking: "更新を確認中", downloading: "取得・検証中",
  ready: "承認待ち", failed: "更新失敗", scheduled: "正常終了時に更新予定",
  applying: "更新を適用中", current: "最新版です"
};
type Action = "check" | "now" | "exit" | "later" | "retry";
type Status = {
  version: string; channel: string; busy: boolean;
  update: {state: keyof typeof states; version: string | null; error: string | null};
  history: {name: string; created_at: string; size: number}[];
};
const fields = {
  latest: ["直近の自動保存（件）", 1000], daily: ["日別（日分）", 3650],
  monthly: ["月別（月分）", 120], updates: ["更新前（版）", 100],
  pulls: ["読込前（件）", 100], history_days: ["NAS履歴（日間）", 3650]
} as const;
type Key = keyof typeof fields;
type Retention = Record<Key, number> & {
  scope: string; revision: string; delete_count: number; delete_bytes: number;
};
const controls = ["sync-push", "sync-pull", "sync-save-path"];
const bytes = (size: number) => size.toLocaleString("ja-JP") + " バイト";
const tabId = Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, "0")).join("");
let saving = false;

export function browserActivity() {
  try {
    const path = byId<HTMLInputElement>("sync-nas-root-input");
    const dirty = dirtyDraftLabels().length > 0 || path.value !== path.defaultValue;
    const busy = saving || hasPendingWrites() ||
      controls.some(id => byId<HTMLButtonElement>(id).disabled);
    return {tab_id: tabId, dirty, busy};
  } catch {
    return {tab_id: tabId, dirty: true, busy: true};
  }
}

export function approvalReason(status: Status | null, local = browserActivity()): string {
  if (!status || typeof status.busy !== "boolean") return "状態が不明のため更新できません。";
  if (local.dirty) return "未保存の変更を保存または取り消してください。";
  if (local.busy) return "生成・診断・同期・保存の完了をお待ちください。";
  if (status.busy) return "他の画面の未保存やサーバーの処理状態を確認してください。";
  if (status.update.state !== "ready" || !status.update.version?.trim())
    return "取得・検証が完了し、承認待ちになった版だけ更新できます。";
  return "";
}

export class Maintenance {
  private status: Status | null = null;
  private pending = false;
  private reading = false;
  private policy?: Retention;
  private loading = false;
  private visible() { return !byId("maintenance").closest("[hidden]") && !document.hidden; }

  initialize() {
    const refresh = () => {
      if (!this.visible()) return;
      void this.refresh();
      if (!this.policy) void this.loadRetention();
    };
    window.addEventListener("shiftplanner:view", refresh);
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("shiftplanner:writing", () => this.render());
    byId("maintenance").addEventListener("input", () => this.render());
    window.addEventListener("shiftplanner:draftchange", () => {
      if (this.visible()) this.render();
    });
    window.setInterval(() => { if (this.visible()) void this.refresh(); }, 10000);
    for (const button of document.querySelectorAll<HTMLButtonElement>("#maintenance [data-update]")) {
      button.onclick = () => void this.update(button.dataset.update as Action, button.textContent!);
    }
    byId("maintenance-report").onclick = () => void this.report();
    byId("retention-save").onclick = () => void this.savePending();
    byId("retention-refresh").onclick = () => void this.loadRetention();
    const scope = byId<HTMLSelectElement>("retention-scope");
    scope.onchange = () => void this.loadRetention();
    for (const [key, [label, max]] of Object.entries(fields)) {
      const wrapper = document.createElement("label");
      const input = document.createElement("input");
      Object.assign(input, {id: "retention-" + key, type: "number", min: "1", max: String(max),
        required: true, className: "field-input w-full"});
      wrapper.append(label, input);
      wrapper.hidden = true;
      byId("retention-fields").append(wrapper);
    }
    byId("retention-fields").oninput = () => this.changed();
    registerDirtyProvider("retention", "バックアップの保持設定", () => this.dirty(), () => {
      if (this.policy) this.fill(this.policy);
    });
    refresh();
  }

  private async read(): Promise<Status> {
    const value = await api<Status>(base + "status", {cache: "no-store"});
    if (!Object.hasOwn(states, value.update.state) || typeof value.busy !== "boolean" ||
        !Array.isArray(value.history) || typeof value.version !== "string" ||
        (value.update.version != null && typeof value.update.version !== "string")) throw Error();
    return value;
  }

  private async refresh() {
    if (this.pending || this.reading) return;
    this.reading = true;
    try {
      this.status = await this.read();
    } catch {
      this.status = null;
    } finally {
      this.reading = false;
      this.render();
    }
  }

  private render() {
    const status = this.status;
    const update = status?.update;
    const reason = approvalReason(status);
    byId("maintenance-version").textContent = status ?
      `現在版 ${status.version}（${status.channel}）　取得版 ${update?.version || "なし"}` : "版情報を取得できません";
    byId("maintenance-state").textContent = update ?
      [states[update.state], update.error].filter(Boolean).join("：") : "通信状態を確認してください。";
    byId("maintenance-reason").textContent = this.pending ? "更新操作を確認中です。" :
      [reason, "再試行は失敗時のみ、延期は承認待ち・予約中のみ可能です。"].filter(Boolean).join(" ");
    const state = update?.state;
    const allowed = {
      check: !state || ["idle", "current", "failed"].includes(state),
      retry: state === "failed", later: state === "ready" || state === "scheduled",
      now: !reason, exit: !reason
    };
    for (const button of document.querySelectorAll<HTMLButtonElement>("#maintenance [data-update]"))
      button.disabled = this.pending || !allowed[button.dataset.update as Action];
    const history = byId("maintenance-history");
    history.replaceChildren(...(status?.history || []).map(item => {
      const row = document.createElement("p");
      row.className = "break-all py-2 border-b";
      row.textContent = `${item.created_at}　${item.name}　${bytes(item.size)}`;
      return row;
    }));
    if (!history.childElementCount) history.textContent = status ? "履歴はありません。" : "履歴を確認できません。";
  }

  private async update(action: Action, label: string) {
    if (this.pending || this.reading) return;
    const version = this.status?.update.version || "";
    const approving = action === "now" || action === "exit";
    const result = byId("maintenance-result");
    this.pending = true;
    this.render();
    result.textContent = "";
    try {
      if (approving) {
        if (approvalReason(this.status)) return;
        if (!await confirmAction(`取得版 ${version} を${label}しますか？`, label)) return;
        this.status = await this.read();
        if (this.status.update.version !== version || approvalReason(this.status)) {
          result.textContent = "状態または対象版が変わりました。更新を中止しました。";
          return;
        }
      }
      if (action === "now") document.body.inert = true;
      await api(base + "update", {
        method: "POST",
        body: JSON.stringify(approving ? {action, version, dirty: false} : {action, version})
      });
      result.textContent = label + "を受け付けました。";
    } catch {
      document.body.inert = false;
      result.textContent = "更新操作を確認できません。状態を再確認してください。";
    } finally {
      this.pending = false;
      this.status = null;
      this.render();
      await this.refresh();
    }
  }

  private async report() {
    const result = byId("maintenance-result");
    try {
      const response = await fetch(base + "report", {cache: "no-store", redirect: "error"});
      if (!response.ok) throw Error();
      const link = document.createElement("a");
      link.href = URL.createObjectURL(await response.blob());
      link.download = "maintenance-report.json";
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      result.textContent = "診断情報のダウンロードを開始しました。";
    } catch {
      result.textContent = "診断情報を保存できませんでした。";
    }
  }

  private dirty() {
    return this.policy !== undefined && this.keys().some(k => this.input(k).valueAsNumber !== this.policy![k]);
  }

  private keys() {
    return (Object.keys(fields) as Key[]).filter(k => (this.policy?.scope === "shared") === (k === "history_days"));
  }

  private input(key: string) { return byId<HTMLInputElement>("retention-" + key); }

  private changed() {
    byId<HTMLButtonElement>("retention-save").disabled = saving || !this.dirty();
    notifyDirtyProvidersChanged();
  }

  private fill(policy: Retention) {
    this.policy = policy;
    byId<HTMLSelectElement>("retention-scope").value = policy.scope;
    for (const k of Object.keys(fields) as Key[]) {
      this.input(k).parentElement!.hidden = !this.keys().includes(k);
      this.input(k).value = String(policy[k]);
    }
    this.changed();
  }

  private async loadRetention() {
    if (saving || this.loading) return;
    this.loading = true;
    const scope = byId<HTMLSelectElement>("retention-scope");
    scope.disabled = true;
    const result = byId("retention-result");
    try {
      if (this.dirty() && !await confirmAction("保持設定の変更を破棄しますか？", "再読込")) return;
      byId("retention-fields").inert = true;
      const policy = await api<Retention>(base + "retention?scope=" + scope.value, {cache: "no-store"});
      if (policy.scope !== scope.value || !policy.revision || !Number.isInteger(policy.daily) || !Number.isInteger(policy.monthly)) throw Error();
      this.fill(policy);
      result.textContent = policy.revision === "initial" ? "初回保存後に履歴整理が有効になります。" :
        `整理対象：${policy.delete_count}件（${bytes(policy.delete_bytes)}）`;
    } catch {
      result.textContent = "保持設定を取得できません。NASの設定と接続を確認してください。";
    } finally {
      if (this.policy) scope.value = this.policy.scope;
      scope.disabled = false;
      this.loading = false;
      byId("retention-fields").inert = false;
    }
  }

  async savePending(): Promise<boolean> {
    if (saving || this.loading) return false;
    if (!this.policy || !this.dirty()) return true;
    const payload = {...this.policy};
    for (const key of this.keys()) {
      if (!this.input(key).reportValidity()) return false;
      payload[key] = this.input(key).valueAsNumber;
    }
    byId<HTMLSelectElement>("retention-scope").disabled = true;
    const result = byId("retention-result");
    saving = true;
    byId("retention-fields").inert = true;
    this.changed();
    try {
      const preview = await api<Retention & {preview_token: string; saved: boolean}>(base + "retention", {
        method: "PUT", body: JSON.stringify(payload)
      });
      if (preview.saved !== false || !preview.preview_token || !Number.isInteger(preview.delete_count) ||
          !Number.isFinite(preview.delete_bytes)) throw Error();
      const summary = `削除予定：${preview.delete_count}件（${bytes(preview.delete_bytes)}）`;
      result.textContent = summary;
      if (!await confirmAction(summary + "。保持設定を保存し、履歴を整理しますか？", "保存して整理")) return false;
      const saved = await api<Retention & {saved: boolean; deleted_count: number}>(base + "retention", {
        method: "PUT", body: JSON.stringify({...payload, preview_token: preview.preview_token})
      });
      if (!saved.saved || !saved.revision) throw Error();
      this.fill({...payload, ...saved});
      result.textContent = `保持設定を保存しました。削除：${saved.deleted_count}件`;
      return true;
    } catch {
      result.textContent = "保存を確認できません。接続と設定の競合を確認し、再読込してください。";
      return false;
    } finally {
      byId<HTMLSelectElement>("retention-scope").disabled = false;
      saving = false;
      byId("retention-fields").inert = false;
      this.changed();
    }
  }
}
