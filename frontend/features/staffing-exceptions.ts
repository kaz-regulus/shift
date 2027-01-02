import { renderGroupGrid, type GroupChoice } from "./group-count-grid";
import { api } from "../core/api";
import { byId, showMessage } from "../core/dom";
import { DraftStore, registerDirtyProvider, notifyDirtyProvidersChanged } from "../core/draft";
import { showView } from "../core/navigation";
import type { Period } from "../core/types";

type Item = {
  target_date: string;
  shift_type_id: string | null;
  group_rule_id: string | null;
  count: number | null;
};
type Snapshot = { items: Item[]; revision: string };
type Choices = { shifts: GroupChoice[]; groups: GroupChoice[] };

const key = (x: Item) => JSON.stringify([x.target_date, x.shift_type_id, x.group_rule_id]);
const sorted = (items: Item[]) => items.map(({target_date, shift_type_id, group_rule_id, count}) =>
  ({target_date, shift_type_id, group_rule_id, count})).sort((a,b) => key(a).localeCompare(key(b)));
const url = (id: string) => `/api/periods/${encodeURIComponent(id)}/staffing-exceptions`;

export function initializeExceptions(current: () => Pick<Period, "id" | "start_date" | "end_date"> | null, groupsDirty: () => boolean) {
  const date = byId<HTMLInputElement>("ex-date");
  const kind = byId<HTMLSelectElement>("ex-kind");
  const target = byId<HTMLSelectElement>("ex-target");
  const mode = byId<HTMLSelectElement>("ex-mode");
  const count = byId<HTMLInputElement>("ex-count");
  const fields = byId<HTMLFieldSetElement>("ex-fields");
  const save = byId<HTMLButtonElement>("ex-save");
  const reset = byId<HTMLButtonElement>("ex-reset");
  const error = byId("ex-error");
  const reload = byId("ex-reload");
  const draft = new DraftStore<Item[]>([]);
  let periodId = "";
  let revision = "";
  let epoch = 0;
  let saving = false;
  let editing = "";
  let pending = false;
  let choices: Choices = { shifts: [], groups: [] };
  const group = () => kind.value === "group";
  const options = () => group() ? choices.groups : choices.shifts;
  const applies = (c: GroupChoice, day: string) => !c.dates || c.dates.includes(day);

  function status() {
    const changes = new Map(draft.baselineValue.map(x => [key(x), x.count]));
    for (const x of draft.value) {
      if (changes.get(key(x)) === x.count) changes.delete(key(x));
      else changes.set(key(x), x.count);
    }
    byId("ex-dirty").textContent = "未保存 " + changes.size + (pending ? "（入力中）" : "");
    reset.disabled = saving || !(pending || draft.dirty || editing);
    save.disabled = saving || !(pending || draft.dirty) || fields.disabled;
    byId("ex-cancel").hidden = !pending && !editing;
  }

  function hint() {
    const c = options().find(x => x.id === target.value);
    count.disabled = mode.value === "off";
    count.min = group() ? "0" : "1";
    const rule = group()
      ? count.disabled ? "最低人数とこのグループの所属制限を解除" : "その日の最低人数を変更"
      : count.disabled ? "固定勤務を残し、自動配置と補充を停止" : "補充を含む最終必要人数を指定";
    byId("ex-hint").textContent = "通常：" + (c?.normal ?? "対象なし") + " / " + rule;
  }

  function populate(preferred = target.value) {
    const available = options().filter(c => applies(c, date.value));
    target.replaceChildren(...available.map(c => new Option(c.label, c.id)));
    if (available.some(c => c.id === preferred)) target.value = preferred;
    else if (pending || editing) target.value = "";
    hint();
  }

  function clear() {
    pending = false;
    editing = "";
    count.value = "";
    mode.value = "change";
    error.textContent = "";
    byId("ex-add").textContent = "追加";
    populate();
    status();
    notifyDirtyProvidersChanged();
  }

  function fail(message: string) {
    error.textContent = message;
    return false;
  }

  function editCell(day: string, id: string, n: number | undefined) {
    if (current()?.id !== periodId) return fail("対象期間を再選択してください。");
    if (groupsDirty()) return fail("勤務グループを先に保存してください。");
    if (editing || pending) return fail("個別の入力を確定または取消してください。");
    const items = draft.value.filter(x => x.group_rule_id !== id || x.target_date !== day);
    if (n !== undefined) {
      items.push({target_date: day, group_rule_id: id, shift_type_id: null, count: n});
    }
    // Keep the active cell mounted while the user enters multiple digits.
    draft.replace(sorted(items), false, false);
    error.textContent = "";
    renderList();
    notifyDirtyProvidersChanged();
    return true;
  }

  function render() {
    const counts = new Map(draft.value.map(x => [key(x), x.count]));
    renderGroupGrid(byId("ex-grid"), date.min, date.max, choices.groups,
      (day, id) => counts.get(JSON.stringify([day, null, id])), editCell,
      () => fail("最低人数は0～9999の整数で入力してください。"));
    renderList();
  }

  function renderList() {
    const list = byId<HTMLTableSectionElement>("ex-list");
    list.replaceChildren();
    for (const item of draft.value) {
      const {target_date: day, group_rule_id: gid, shift_type_id: sid, count: n} = item;
      const c = (gid ? choices.groups : choices.shifts).find(x => x.id === (gid ?? sid));
      const valid = c && applies(c, day);
      const weekday = "日月火水木金土"[new Date(day).getUTCDay()];
      const normal = c?.normal.match(/(\d+)名/);
      const delta = normal && n !== null ? n - Number(normal[1]) : 0;
      const after = n === null ? "無効" : (gid ? "最低" : "") + n + "名" +
        (delta ? (delta > 0 ? "（増）" : "（減）") : "");
      const row = list.insertRow();
      for (const value of [day.slice(5).replace("-", "/") + "(" + weekday + ")",
        gid ? "グループ" : "勤務区分", c?.label ?? gid ?? sid, valid ? c.normal :
        (c ? "適用日外" : "対象なし・使用停止") + "：再設定または削除", after]) {
        row.insertCell().textContent = value;
      }
      const actions = row.insertCell();
      for (const label of ["編集", "削除"]) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "button-secondary";
        button.textContent = label;
        button.onclick = () => {
          if (pending) return void fail("入力を確定または取消してください。");
          clear();
          if (label === "削除") {
            draft.replace(draft.value.filter(x => key(x) !== key(item)));
            return;
          }
          editing = key(item);
          date.value = day;
          kind.value = gid ? "group" : "shift";
          mode.value = n === null ? "off" : "change";
          count.value = String(n ?? "");
          populate(gid ?? sid ?? "");
          byId("ex-add").textContent = "更新";
          status();
          date.focus();
        };
        actions.append(button);
      }
    }
    status();
  }

  function add() {
    if (!date.value || !date.validity.valid) return fail("対象期間内の日付を選択してください。");
    const c = options().find(x => x.id === target.value && applies(x, date.value));
    if (!c) return fail("適用可能な対象を選択してください。");
    if (group() && groupsDirty()) return fail("勤務グループを先に保存してください。");
    const n = mode.value === "off" ? null : count.valueAsNumber;
    if (n !== null && (!Number.isSafeInteger(n) || n < (group() ? 0 : 1) || n > 9999))
      return fail(group() ? "最低人数は0～9999の整数で入力してください。"
        : "1～9999の整数を入力してください。0名の場合は「無効」を選択してください。");
    const item = {target_date: date.value, shift_type_id: group() ? null : c.id,
      group_rule_id: group() ? c.id : null, count: n};
    const rest = draft.value.filter(x => key(x) !== editing);
    if (rest.some(x => key(x) === key(item)))
      return fail("登録済みです。入力取消後、該当行の「編集」を選択してください。");
    draft.replace(sorted([...rest, item]));
    clear();
    return true;
  }

  async function load() {
    const period = current();
    if (saving) return;
    const preserve = draft.dirty || pending;
    if (preserve && periodId !== period?.id) return void fail("未保存の例外があります。元の期間に戻ってください。");
    const token = ++epoch;
    periodId = period?.id ?? "";
    fields.disabled = true;
    reload.hidden = true;
    byId("ex-select").hidden = !!period;
    byId("ex-period").textContent = period ? period.start_date + " ～ " + period.end_date : "対象期間を選択すると例外を登録できます。";
    if (!preserve) {
      choices = { shifts: [], groups: [] };
      date.value = date.min = period?.start_date ?? "";
      date.max = period?.end_date ?? "";
      draft.commit([]);
      clear();
    }
    status();
    if (!period) return;
    try {
      const result = await api<Snapshot & {choices: Choices}>(url(period.id));
      if (token !== epoch || current()?.id !== period.id) return;
      choices = result.choices;
      // Group choices participate in the revision. Never adopt concurrent exception edits.
      const items = sorted(result.items);
      const conflict = preserve && JSON.stringify(items) !== JSON.stringify(draft.baselineValue);
      revision = conflict ? "" : result.revision;
      if (!preserve) draft.commit(items);
      error.textContent = "";
      fields.disabled = false;
      populate();
      render();
      if (conflict) {
        reload.hidden = false;
        fail("保存済みの例外が変更されました。変更を控え、全取消後に再読込してください。");
      }
    } catch (e) {
      if (token !== epoch) return;
      reload.hidden = false;
      fail("例外の読込に失敗しました。" + String(e));
    }
  }

  async function savePending() {
    if (saving) return false;
    if (!pending && !draft.dirty) return true;
    if (!periodId || current()?.id !== periodId || fields.disabled) return fail("対象期間と読込状態を確認してください。");
    if (!revision) return fail("変更を控え、全取消後に再読込してください。");
    if (pending && !add()) return false;
    if (!draft.dirty) return true;
    if (groupsDirty() && [...draft.value, ...draft.baselineValue].some(x => x.group_rule_id)) return fail("勤務グループを先に保存してください。");
    const token = ++epoch;
    saving = true;
    fields.disabled = true;
    status();
    try {
      const result = await api<Snapshot>(url(periodId), {
        method: "PUT", body: JSON.stringify({items: draft.value, revision})
      });
      if (token !== epoch || current()?.id !== periodId) return false;
      revision = result.revision;
      draft.commit(sorted(result.items));
      clear();
      showMessage("日付別例外を保存しました。");
      return true;
    } catch (e) {
      reload.hidden = false;
      return fail(String(e) + " 更新競合の場合は変更を控え、全取消後に再読込してください。");
    } finally {
      saving = false;
      fields.disabled = false;
      status();
      notifyDirtyProvidersChanged();
    }
  }

  function discard() {
    if (saving) return;
    draft.reset();
    clear();
    if (!revision || fields.disabled) void load();
  }

  registerDirtyProvider("exceptions", "日付別例外設定", () => pending || draft.dirty || saving, discard);
  draft.subscribe(render);
  for (const input of [date, kind, target, mode, count]) {
    input.addEventListener(input === count ? "input" : "change", () => {
      error.textContent = "";
      if (input === date || input === kind) {
        populate();
        if (input === kind || !target.value) target.selectedIndex = 0;
      }
      if (editing || input === count || input === mode) pending = true;
      hint();
      status();
      notifyDirtyProvidersChanged();
    });
  }
  byId("ex-select").onclick = async () => {
    if (await showView("schedule")) byId("period-select").focus();
  };
  byId("ex-add").onclick = () => { add(); };
  byId("ex-cancel").onclick = clear;
  reset.onclick = discard;
  reload.onclick = () => void load();
  save.onclick = () => void savePending();
  void load();
  return { load, savePending };
}
