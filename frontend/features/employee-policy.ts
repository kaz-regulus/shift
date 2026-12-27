import type { Employee, EmployeeRestriction, PartWeeklyDefaultsResponse, ShiftType } from "../core/types";

export function linkedEmployeeChange(employee: Employee, change: Partial<Employee>) {
  const patch = { ...change };
  const memory = { ...employee.remembered_settings };
  const restored: string[] = [];
  function toggle<K extends keyof typeof memory>(key: K, enabled: boolean, off: Employee[K], label: string) {
    patch.remembered_settings = memory;
    if (!enabled) {
      memory[key] = employee[key];
      patch[key] = off;
    } else {
      const value = memory[key];
      delete memory[key];
      if (value == null || (typeof value === "number" && !Number.isFinite(value))) return;
      patch[key] = value;
      restored.push(label + (typeof value === "boolean" ? (value ? "可" : "不可") : value + "回"));
    }
  }
  const night = change.can_work_night;
  if (night !== undefined && night !== employee.can_work_night) {
    toggle("night_min", night, 0, "夜勤最低目安");
    toggle("night_target", night, 0, "夜勤目標");
    toggle("night_max", night, 0, "夜勤最大");
    toggle("can_be_night_leader", night, false, "夜勤リーダー");
  }
  const early = change.can_extra_early;
  if (early !== undefined && early !== employee.can_extra_early)
    toggle("extra_early_max", early, 0, "バイト早出最大");
  if (change.primary_floor && (change.primary_floor === "COMMON") !== (employee.primary_floor === "COMMON"))
    toggle("can_cross_floor_support", change.primary_floor !== "COMMON", false, "他階応援");
  return { patch, notification: restored.length ? "復元しました：" + restored.join("、") : "" };
}

export type EmployeeIssue = { severity: "error" | "warning" | "notice"; message: string; field: string; code: string };
type EmployeeWithDetails = Employee & {
  restrictions?: EmployeeRestriction;
  defaults?: PartWeeklyDefaultsResponse;
};

export function employeeIssues(employee: EmployeeWithDetails, shifts: ShiftType[]): EmployeeIssue[] {
  const issues: EmployeeIssue[] = [];
  function add(field: string, code: string, message: string, severity: EmployeeIssue["severity"] = "error") {
    issues.push({ field: "employee-" + field, code, message, severity });
  }
  const e = employee;
  if (!e.name.trim() || Array.from(e.name).length > 120)
    add("basic-name", "name", "氏名は空白だけにせず120文字以内で入力してください。");
  if (e.hired_on && e.retired_on && e.retired_on < e.hired_on)
    add("set-retired-on", "retirement", "退職日は入職日以降にしてください。");
  const valid = (n: number, min: number, max: number) => Number.isInteger(n) && n >= min && n <= max;
  const memory = e.remembered_settings;
  if (memory) {
    const counts = [memory.night_min, memory.night_target, memory.night_max]
      .filter((n): n is number => n !== undefined);
    if (counts.some((n, i) => !valid(n, 0, 31) || (i > 0 && counts[i - 1] > n)))
      add("can-night", "remembered_night", "夜勤可をオンにして、記憶した回数と大小関係を修正してください。");
    if (memory.extra_early_max !== undefined && !valid(memory.extra_early_max, 0, 31))
      add("can-extra-early", "remembered_early", "バイト早出可をオンにして、記憶した上限を修正してください。");
  }
  if (e.can_work_night) {
    if (!valid(e.night_min, 0, 31)) add("night-min", "night_min", "夜勤最低目安は0～31回で入力してください。");
    if (!valid(e.night_target, 0, 31)) add("night-target", "night_target", "夜勤目標は0～31回で入力してください。");
    if (!valid(e.night_max, 1, 31)) add("night-max", "night_max", "夜勤最大は1～31回で入力してください。");
    if (valid(e.night_target, 0, 31) && valid(e.night_min, 0, 31) && e.night_min > e.night_target)
      add("night-min", "night_min_order", "夜勤最低目安を目標以下にしてください。");
    if (valid(e.night_max, 1, 31) && e.night_target > e.night_max)
      add("night-target", "night_target_order", "夜勤目標を最大以下にしてください。");
  } else if (e.can_be_night_leader || e.night_min || e.night_target || e.night_max) {
    add("can-night", "night_disabled", "夜勤不可です。夜勤可を切り替えてリーダーと回数を解除してください。");
  }
  if (e.can_extra_early && !valid(e.extra_early_max, 1, 31))
    add("extra-early-max", "extra_early_max", "バイト早出最大は1～31回で入力してください。");
  if (e.max_consecutive_days !== null && !valid(e.max_consecutive_days, 1, 14))
    add("max-consecutive", "consecutive", "最大連勤は空欄または1～14日で入力してください。");
  if (!valid(e.default_holiday_target_units, 0, 62))
    add("default-holiday", "holiday", "既定公休は0～31日を半日単位で入力してください。");
  if (!valid(e.default_paid_leave_target_units, 0, 62))
    add("default-paid", "paid", "既定有休は0～31日を半日単位で入力してください。");

  const { restrictions: r, defaults } = employee;
  const byId = new Map(shifts.map(s => [s.id, s]));
  function checkRef(field: string, id?: string | null, category?: string | null) {
    if (id && !byId.has(id)) add(field, "unknown_shift", "存在しない勤務区分を選び直してください。");
    if (category === "ABSENCE" || (id && byId.get(id)?.category === "ABSENCE"))
      add(field, "absence_ban", "欠勤は禁止に指定できません。");
  }
  const circle = (s: ShiftType) => s.code === "FULL_TIME_REQUEST_DAY" || s.symbol === "○";
  function eligible(s: ShiftType) {
    return s.active && (!s.part_time_only || e.employment_type === "PART_TIME") &&
      (!circle(s) || e.employment_type === "FULL_TIME") &&
      (s.category !== "NIGHT" || e.can_work_night) && (!s.is_night_leader || e.can_be_night_leader) &&
      (e.can_extra_early || (s.code !== "SHIFT_EXTRA_EARLY" && s.symbol !== "バ早")) &&
      !r?.shift_bans.includes(s.id) && !r?.category_bans.includes(s.category);
  }
  function candidate(s: ShiftType) {
    if (!eligible(s)) return false;
    const listed = r?.allowed_shift_types.includes(s.id);
    if (r?.allowed_shift_types.length && !listed) return false;
    if (["3F", "4F"].includes(s.floor) && s.floor !== e.primary_floor &&
        e.primary_floor !== "COMMON" && !e.can_cross_floor_support) return false;
    const half = s.holiday_units === 1 && s.paid_leave_units === 0 &&
      ["EARLY_REST", "REST_EARLY", "SHIFT_EARLY_REST", "SHIFT_REST_EARLY"].includes(s.code);
    if (half && (!e.can_auto_half_day || e.ignore_holiday_target || e.employment_type !== "FULL_TIME"))
      return false;
    // 期間未選択時は曜日既定が適用され得る日を候補に含める。
    return !s.request_only || (circle(s) && listed) ||
      (defaults && [...defaults.items, ...defaults.nth_items].some(d =>
        d.request_type === "SHIFT" && d.shift_type_id === s.id &&
        !r?.weekday_bans.some(b => b.weekday === d.weekday && (!b.nth || ("nth" in d && b.nth === d.nth)) &&
          (b.shift_type_id === s.id || b.category === s.category))));
  }
  if (r) {
    for (const id of r.shift_bans) checkRef("shift-ban-list", id);
    for (const category of r.category_bans) checkRef("shift-ban-list", null, category);
    for (const b of r.sequence_bans) {
      checkRef("sequence-ban-list", b.preceding_shift_type_id, b.preceding_category);
      checkRef("sequence-ban-list", b.following_shift_type_id, b.following_category);
    }
    for (const b of r.weekday_bans) {
      checkRef("weekday-ban-list", b.shift_type_id, b.category);
      if (!valid(b.nth, 0, 5) || !valid(b.weekday, 0, 6))
        add("weekday-ban-list", "weekday_ban", "禁止の曜日・第何週を選び直してください。");
    }
    for (const id of r.allowed_shift_types) {
      if (!byId.get(id)?.counts_as_work_day)
        add("allowed-shift-list", "allowed_shift", "勤務種既定には存在する勤務日の区分を指定してください。");
    }
    const work = shifts.filter(s => s.counts_as_work_day && s.category !== "POST_NIGHT");
    if (e.active && work.length && !work.some(candidate))
      add("allowed-shift-list", "no_candidate", "通常の出勤候補がありません。勤務種既定・禁止・資格・所属を確認してください。", "warning");
  }
  if (defaults) {
    const seen = new Set<string>();
    for (const d of [...defaults.items, ...defaults.nth_items]) {
      const nth = "nth" in d ? Number(d.nth) : 0;
      const field = "nth" in d ? "part-nth-default-list" : "part-weekly-defaults";
      const key = nth + ":" + d.weekday;
      if (!valid(d.weekday, 0, 6) || ("nth" in d && !valid(nth, 1, 5)) || seen.has(key))
        add(field, "default_day", "曜日既定の曜日・第何週・重複を確認してください。");
      seen.add(key);
      const shift = byId.get(d.shift_type_id || "");
      if (!shift && (d.shift_type_id || d.request_type === "SHIFT"))
        add(field, "default_shift", "曜日既定の勤務区分を選び直してください。");
      else if (shift && (!eligible(shift) || r?.weekday_bans.some(b => b.weekday === d.weekday &&
        (!b.nth || b.nth === nth) && (b.shift_type_id === shift.id || b.category === shift.category))))
        add(field, "default_conflict", "曜日既定の勤務と資格・雇用・禁止を確認してください。", "warning");
    }
  }
  return issues;
}
