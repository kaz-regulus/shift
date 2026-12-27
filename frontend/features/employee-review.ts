import { api, ApiRequestError } from "../core/api";
import { confirmAction } from "../core/confirm";
import { byId } from "../core/dom";
import type { Employee, PeriodDetail, ShiftType } from "../core/types";
import { employeeIssues } from "./employee-policy";

const levels = {error: "設定エラー", warning: "重大警告", notice: "注意"};
export type Check = {
  target_date?: string | null;
  employee_id?: string | null;
  severity: keyof typeof levels;
  field?: string;
  code: string;
  message: string;
};
type Saved = {items: Employee[]; created: {client_id: string; id: string}[]; checks?: Check[]};

export class EmployeeReview {
  private sequence = 0;
  private saved: Check[] = [];
  private status = "未確認";
  private issues: Check[] = [];
  private names = new Map<string, string>();

  private describe(issue: Check) {
    const name = this.names.get(issue.employee_id ?? "");
    return [name, issue.target_date].filter(v => v && !issue.message.includes(v)).concat(issue.message).join(" ");
  }

  focusError() {
    const error = this.issues.find(i => i.severity === "error");
    if (error?.employee_id) this.select(error.employee_id, error.field);
    return !!error;
  }

  constructor(private period: () => PeriodDetail | null,
              private redraw: () => void,
              private select: (id: string, field?: string) => void) {}

  bind() {
    const button = byId("employee-check-details");
    const list = byId("employee-check-list");
    button.onclick = () => {
      list.hidden = !list.hidden;
      button.setAttribute("aria-expanded", String(!list.hidden));
      button.textContent = list.hidden ? "詳細" : "閉じる";
    };
    byId("employee-check-retry").onclick = () => void this.refresh();
  }

  async refresh() {
    const seq = ++this.sequence;
    const id = this.period()?.id;
    this.status = "確認中";
    this.saved = [];
    this.redraw();
    try {
      const url = "/api/employees/checks" + (id ? "?period_id=" + encodeURIComponent(id) : "");
      const {checks} = await api<{checks: Check[]}>(url);
      if (seq !== this.sequence) return;
      this.saved = checks;
      this.status = "";
    } catch {
      if (seq !== this.sequence) return;
      this.status = "検査失敗・未確認";
    }
    this.redraw();
  }

  render(items: Employee[], shifts: ShiftType[], current: string | null, dirty: boolean) {
    const names = new Map(items.map(e => [e.id, e.name]));
    this.names = names;
    const local = items.flatMap(e => employeeIssues(e, shifts).map(issue => ({...issue, employee_id: e.id})));
    const unchecked = this.saved.find(s => s.code === "unchecked");
    this.issues = [...local, ...this.saved.filter(s => s.code !== "unchecked" &&
      (!s.employee_id || names.has(s.employee_id)) && !local.some(i =>
      i.employee_id === s.employee_id && (i.code === s.code ||
      (i.code === "no_candidate" && s.code === "NO_WORK_CANDIDATE"))))];
    const period = this.period();
    const summary = Object.entries(levels).map(([key,label]) =>
      label + " " + this.issues.filter(i => i.severity === key).length + "件");
    const scope = period ? period.start_date + " ～ " + period.end_date : "期間未選択：希望・人数は未確認";
    byId("employee-check-summary").textContent = [...summary, scope, this.status, period && unchecked?.message,
      dirty ? "期間・全体の判定は保存時に更新" : ""].filter(Boolean).join("　");
    byId("employee-check-retry").hidden = !this.status.includes("失敗");
    const list = byId("employee-check-list");
    const personal = byId("employee-check-personal");
    list.replaceChildren();
    personal.replaceChildren();
    document.querySelectorAll(".employee-field-issue").forEach(el => el.remove());
    for (const issue of this.issues) {
      const id = issue.employee_id;
      const node = document.createElement(id ? "button" : "p");
      node.className = "employee-issue";
      node.dataset.checkLevel = issue.severity;
      node.textContent = levels[issue.severity] + "｜" + this.describe(issue);
      if (id && node instanceof HTMLButtonElement) {
        node.type = "button";
        node.dataset.checkEmployee = id;
        node.onclick = () => this.select(id, issue.field);
        if (id === current) {
          const copy = node.cloneNode(true) as HTMLButtonElement;
          copy.onclick = node.onclick;
          personal.append(copy);
          const field = document.getElementById(issue.field || "");
          if (field && !issue.target_date) {
            const hint = document.createElement("small");
            hint.className = "employee-field-issue employee-issue";
            hint.dataset.checkLevel = issue.severity;
            hint.textContent = issue.message;
            (field.closest("label") || field).after(hint);
          }
        }
      }
      list.append(node);
    }
    personal.hidden = !personal.childElementCount;
    if (!this.issues.length) list.textContent = this.status || "確認した範囲で指摘はありません。";
    for (const row of document.querySelectorAll<HTMLElement>("#employee-table-body [data-employee-id]")) {
      const id = row.dataset.employeeId!;
      const matches = this.issues.filter(i => i.employee_id === id);
      row.querySelector(".employee-marker")?.remove();
      if (!matches.length) continue;
      const first = matches.find(i => i.severity === "error") ?? matches.find(i => i.severity === "warning") ?? matches[0];
      const button = document.createElement("button");
      button.type = "button";
      button.className = "employee-marker";
      button.dataset.checkEmployee = id;
      button.dataset.checkLevel = first.severity;
      button.textContent = first.severity === "error" ? "×" : first.severity === "warning" ? "!" : "i";
      button.title = names.get(id) + "：" + levels[first.severity] + "など計" + matches.length + "件";
      button.setAttribute("aria-label", button.title);
      button.onclick = () => this.select(id, first.field);
      row.children[1].prepend(button);
    }
  }

  async save(items: unknown[]): Promise<Saved | null> {
    const period_id = this.period()?.id ?? null;
    let confirmed_warning_token: string | undefined;
    const seq = ++this.sequence;
    while (true) {
      try {
        const result = await api<Saved>("/api/employees/batch", {
          method: "PUT", body: JSON.stringify({items, delete_ids: [], period_id, confirmed_warning_token})
        });
        if (seq === this.sequence) {
          this.saved = result.checks ?? [];
          this.status = result.checks ? "" : "未確認";
        }
        return result;
      } catch (error) {
        if (!(error instanceof ApiRequestError)) throw error;
        const {checks, warnings, warning_token} = error.payload;
        if (typeof warning_token !== "string" || !Array.isArray(warnings) ||
            !Array.isArray(checks) || confirmed_warning_token === warning_token) throw error;
        if (seq !== this.sequence) return null;
        const previous = this.saved;
        const status = this.status;
        this.saved = checks;
        this.status = "保存前の検査結果";
        this.redraw();
        const message = ["新規・悪化した重大警告があります。", ...warnings.map(w => this.describe(w)),
          "希望や必要人数は変更せず、職員設定を保存しますか？"].join("\n");
        const accepted = await confirmAction(message, "警告を確認して保存");
        if (seq !== this.sequence) return null;
        this.saved = previous;
        this.status = status;
        this.redraw();
        if (!accepted) return null;
        confirmed_warning_token = warning_token;
      }
    }
  }
}
