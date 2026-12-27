import { byId, showMessage } from "../core/dom";
import { showView } from "../core/navigation";
import { state } from "../core/state";
import type { Period } from "../core/types";
import type { ScheduleFeature } from "./schedule";

function range(period: Period) {
  return period.start_date + " 〜 " + period.end_date;
}

export function initializeDashboard(schedule: ScheduleFeature) {
  const sharing = () => void showView("operations");
  for (const id of ["open-sharing", "nas-review", "dashboard-sync"]) byId(id).onclick = sharing;
  async function open(period: Period | undefined, mode: "schedule" | "request") {
    try {
      if (!(await showView("schedule"))) return;
      if (period && period.id !== state.period?.id) await schedule.applyUrlState(period.id);
      schedule.selectWorkspace(mode);
    } catch (error) {
      showMessage(error instanceof Error ? error.message : "勤務表を開けませんでした。", "error");
    }
  }

  function render() {
    const recent = state.periods.slice().sort((a,b) => b.start_date.localeCompare(a.start_date));
    const period = state.period || recent[0];
    const version = state.version;
    const errors = version?.current_rule_errors;
    byId("resume-label").textContent = state.period ? "前回の作業" : "直近の対象期間";
    byId("resume-period").textContent = period ? range(period) : "最初の勤務表を作成";
    byId("resume-version").textContent = version ? `選択中：第${version.version_number}版` : "";
    byId("resume-request").textContent = period ? "勤務希望を開く" : "対象期間を作成";
    byId("resume-request").onclick = () => void open(period, "request");
    byId("resume-result").hidden = !period || (state.period !== null && !state.period.versions.length);
    byId("resume-result").onclick = () => void open(period, "schedule");
    byId("dashboard-check").textContent = !period ? "シフト作成で対象期間を登録してください。"
      : !state.period ? "対象期間を開いて勤務希望を確認してください。"
      : !state.period.versions.length ? "まだ勤務表が生成されていません。"
      : !version ? "生成後勤務表で保存版を選択してください。"
      : !errors ? "勤務条件の確認結果は未取得です。"
      : errors.length ? `第${version.version_number}版：勤務条件の確認が${errors.length}件必要です。`
      : version.condition_changes == null ? "生成時の条件記録がないため、変更前後は比較できません。"
      : version.condition_changes.length ? `生成後に条件が${version.condition_changes.length}件変わりました。勤務表で確認してください。`
      : "選択中の勤務表に検証エラーはありません。";
    byId("recent-periods").replaceChildren(...recent.slice(0, 5).map(item => {
      const button = document.createElement("button");
      button.className = "recent-period";
      button.type = "button";
      button.textContent = range(item);
      button.onclick = () => void open(item, "request");
      return button;
    }));
    if (!recent.length) byId("recent-periods").textContent = "対象期間は未登録です。";
  }
  window.addEventListener("shiftplanner:view", render);
  render();
  return render;
}
