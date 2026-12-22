// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { renderSimultaneousStaffingDetails, type SimultaneousStaffingIssue } from "./diagnostic-staffing";

const issue: SimultaneousStaffingIssue = {
  shift_requirements: [
    { shift_type_id: "early", shift_symbol: "4早", required_count: 1 },
    { shift_type_id: "night", shift_symbol: "4夜", required_count: 1 }
  ],
  assignable_count: 1,
  shortage_count: 1,
  candidate_employees: [{ employee_id: "A", employee_name: "職員A", shift_symbols: ["4早", "4夜"] }],
  excluded_employees: [
    { employee_id: "B", employee_name: "職員B", reasons: ["4早: 希望休", "4夜: 希望休"] },
    { employee_id: "C", employee_name: "職員C", reasons: ["4早: 有休希望", "4夜: 有休希望"] }
  ]
};

describe("simultaneous staffing diagnosis", () => {
  it("renders required counts, distinct candidates and per-employee exclusions as lists", () => {
    document.body.innerHTML = renderSimultaneousStaffingDetails(issue);
    expect(document.body.textContent).toContain("4早: 1名");
    expect(document.body.textContent).toContain("同時配置可能: 1名 / 不足: 1名");
    expect(document.body.textContent).toContain("職員A: 4早、4夜");
    expect(document.querySelector("details summary")?.textContent).toContain("候補にならない職員と理由（2名）");
    const rows = document.querySelectorAll("details > ul > li");
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain("職員B");
    expect(rows[1].textContent).toContain("職員C");
    expect(rows[0].querySelectorAll("li")).toHaveLength(2);
    expect(document.querySelector("details > ul")?.classList.contains("overflow-y-auto")).toBe(true);
  });

  it("escapes names, shift symbols and reasons rather than interpreting HTML", () => {
    document.body.innerHTML = renderSimultaneousStaffingDetails({
      ...issue,
      shift_requirements: [{ shift_type_id: "<id>", shift_symbol: "<script>alert(1)</script>", required_count: 1 }],
      candidate_employees: [{ employee_id: "A", employee_name: "<img src=x>", shift_symbols: ["<b>勤務</b>"] }],
      excluded_employees: [{ employee_id: "B", employee_name: "<svg>", reasons: ["<script>禁止</script>"] }]
    });
    expect(document.querySelector("script, img, svg, b")).toBeNull();
    expect(document.body.textContent).toContain("<img src=x>");
  });

  it("supports zero candidates and legacy diagnostic responses", () => {
    expect(renderSimultaneousStaffingDetails({})).toBe("");
    const html = renderSimultaneousStaffingDetails({ ...issue, candidate_employees: [], excluded_employees: [] });
    expect(html).toContain("候補職員はいません。");
    expect(html).not.toContain("<details");
  });

  it("keeps detected issues when a later diagnostic probe times out", () => {
    const source = readFileSync("frontend/features/schedule.ts", "utf8");
    expect(source).toContain("renderSimultaneousStaffingDetails(issue)");
    expect(source).toContain("result.timed_out && (diagnosticHtml || issueHtml)");
    expect(source).toContain("上記の検出済みの原因は確認できています。");
    expect(source).toContain("競合する勤務希望");
    expect(source).toContain("issue.request_conflicts");
  });
});
