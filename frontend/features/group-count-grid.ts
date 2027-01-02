import { normalizeLegacyGroupName } from "./staffing";

export type GroupChoice = {
  id: string;
  label: string;
  normal: string;
  dates?: string[];
  scope?: string;
  members?: Record<string, string>;
  min_count?: number;
};

function groupRows(choices: GroupChoice[]) {
  const rows: { key: string; name: string; symbols: string; days: Map<string, GroupChoice> }[] = [];
  for (const choice of choices) {
    const weekly = choice.scope === "WEEKDAY";
    const name = weekly ? normalizeLegacyGroupName(choice.label) : choice.label;
    const ids = Object.keys(choice.members ?? {}).sort();
    const key = weekly ? JSON.stringify([name, ids]) : choice.id;
    const dates = choice.dates ?? [];
    let row = rows.find(r => r.key === key && dates.every(day => !r.days.has(day)));
    if (!row) {
      row = { key, name, symbols: Object.values(choice.members ?? {}).join("  "), days: new Map() };
      rows.push(row);
    }
    for (const day of dates) row.days.set(day, choice);
  }
  return rows;
}

export function renderGroupGrid(
  host: HTMLElement, start: string, end: string, choices: GroupChoice[],
  read: (day: string, id: string) => number | null | undefined,
  update: (day: string, id: string, count: number | undefined) => boolean,
  invalid: () => void
) {
  if (!start || !end || !choices.length) {
    host.textContent = start ? "この期間に適用する勤務グループがありません。" : "";
    return;
  }
  const table = document.createElement("table");
  table.setAttribute("aria-label", "日付別の勤務グループ最低人数");
  const header = table.createTHead().insertRow();
  const corner = document.createElement("th");
  corner.textContent = "勤務グループ";
  header.append(corner);
  const dates: string[] = [];
  for (let t = Date.parse(start); t <= Date.parse(end); t += 86400000) {
    const date = new Date(t);
    dates.push(date.toISOString().slice(0, 10));
    const th = document.createElement("th");
    th.scope = "col";
    th.dataset.weekday = String(date.getUTCDay());
    th.textContent = `${date.getUTCMonth()+1}/${date.getUTCDate()}\n${"日月火水木金土"[date.getUTCDay()]}`;
    header.append(th);
  }
  const body = table.createTBody();
  for (const group of groupRows(choices)) {
    const row = body.insertRow();
    const name = document.createElement("th");
    name.scope = "row";
    name.textContent = group.name;
    const symbols = document.createElement("small");
    symbols.textContent = group.symbols;
    name.append(symbols);
    row.append(name);
    for (const day of dates) {
      const td = row.insertCell();
      const choice = group.days.get(day);
      if (!choice) {
        td.textContent = "―";
        continue;
      }
      const input = document.createElement("input");
      input.inputMode = "numeric";
      input.autocomplete = "off";
      input.setAttribute("aria-label", group.name + " " + day + " 最低人数");
      input.title = choice.label + " " + day + " 通常 " + choice.normal;
      input.setAttribute("aria-describedby", "ex-grid-help");
      const normal = String(choice.min_count ?? choice.normal.match(/\d+/)?.[0] ?? "");
      let value = read(day, choice.id);
      function display() {
        input.value = value === null ? "無効" : String(value ?? "");
        input.placeholder = normal;
        input.classList.toggle("overridden", value !== undefined);
      }
      display();
      input.onfocus = () => input.select();
      input.oninput = event => {
        if ((event as InputEvent).isComposing) return;
        const raw = input.value.normalize("NFKC");
        if (!/^\d*$/.test(raw) || Number(raw) > 9999) {
          invalid();
          display();
          input.select();
          return;
        }
        const next = raw === "" ? undefined : Number(raw);
        if (update(day, choice.id, next)) value = next;
        display();
      };
      input.onkeydown = event => {
        if (event.isComposing) return;
        if (event.key === "Delete") {
          event.preventDefault();
          if (update(day, choice.id, undefined)) value = undefined;
          display();
        }
        if (event.key !== "Enter") return;
        event.preventDefault();
        const delta = event.shiftKey ? -1 : 1;
        for (let i = row.sectionRowIndex + delta; body.rows[i]; i += delta) {
          const next = body.rows[i].cells[td.cellIndex].querySelector("input");
          if (next) {
            next.focus();
            break;
          }
        }
      };
      td.append(input);
    }
  }
  const { scrollLeft, scrollTop } = host;
  host.replaceChildren(table);
  host.scrollLeft = scrollLeft;
  host.scrollTop = scrollTop;
}
