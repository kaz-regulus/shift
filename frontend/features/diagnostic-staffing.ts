import { escapeHtml } from "../core/dom";

export interface SimultaneousStaffingIssue {
  shift_requirements?: Array<{ shift_type_id: string; shift_symbol: string; required_count: number }>;
  assignable_count?: number;
  shortage_count?: number;
  candidate_employees?: Array<{ employee_id: string; employee_name: string; shift_symbols: string[] }>;
  excluded_employees?: Array<{ employee_id: string; employee_name: string; reasons: string[] }>;
}

export function renderSimultaneousStaffingDetails(issue: SimultaneousStaffingIssue): string {
  if (!issue.shift_requirements?.length) return "";
  const requirements = issue.shift_requirements.map((item) =>
    `<li>${escapeHtml(item.shift_symbol)}: ${escapeHtml(String(item.required_count))}名</li>`
  ).join("");
  const candidates = (issue.candidate_employees || []).map((employee) =>
    `<li>${escapeHtml(employee.employee_name)}: ${escapeHtml(employee.shift_symbols.join("、"))}</li>`
  ).join("");
  const exclusions = (issue.excluded_employees || []).map((employee) =>
    `<li class="py-1"><strong>${escapeHtml(employee.employee_name)}</strong><ul class="list-disc pl-5">${employee.reasons.map((reason) =>
      `<li>${escapeHtml(reason)}</li>`
    ).join("")}</ul></li>`
  ).join("");
  return `<div class="mt-2 space-y-2 text-sm break-words">
    <div><strong>必要勤務</strong><ul class="list-disc pl-5 tabular-nums">${requirements}</ul></div>
    <p class="tabular-nums">同時配置可能: ${escapeHtml(String(issue.assignable_count ?? 0))}名 / 不足: ${escapeHtml(String(issue.shortage_count ?? 0))}名</p>
    <div><strong>候補職員と配置可能な勤務</strong>${candidates ? `<ul class="list-disc pl-5">${candidates}</ul>` : "<p>候補職員はいません。</p>"}</div>
    ${exclusions ? `<details class="rounded-md border border-red-200 p-2">
      <summary class="cursor-pointer font-semibold">候補にならない職員と理由（${issue.excluded_employees?.length}名）</summary>
      <ul class="mt-2 max-h-64 overflow-y-auto">${exclusions}</ul>
    </details>` : ""}
    <p>候補は重複せず数えています。単日の不足解消だけで、期間全体の生成成功が確定するものではありません。</p>
  </div>`;
}
