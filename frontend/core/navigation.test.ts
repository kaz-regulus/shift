import { beforeEach, describe, expect, it, vi } from "vitest";

import { initializeNavigation, showView } from "./navigation";
import { state, type ViewName } from "./state";

function setupNavigationDom(): HTMLElement {
  document.body.innerHTML = `
    <nav>
      ${(["dashboard", "employees", "shifts"] as ViewName[])
        .map((view) => `<button data-view="${view}">${view}</button>`)
        .join("")}
    </nav>
    <main id="main-content" tabindex="-1">
      <section data-panel="dashboard"></section>
      <section data-panel="employees"></section>
      <section data-panel="shifts"></section>
    </main>
  `;
  return document.getElementById("main-content") as HTMLElement;
}

describe("showView", () => {
  beforeEach(() => {
    localStorage.clear();
    Object.defineProperty(globalThis, "CSS", {
      configurable: true,
      value: { escape: (value: string) => value }
    });
    state.view = "dashboard";
  });

  it("resets the main scroll position when switching tabs", async () => {
    const mainContent = setupNavigationDom();
    const focusSpy = vi
      .spyOn(mainContent, "focus")
      .mockImplementation(() => undefined);
    state.view = "employees";
    mainContent.scrollTop = 120;

    const changed = await showView("shifts", { history: "none" });

    expect(changed).toBe(true);
    expect(mainContent.scrollTop).toBe(0);
    expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true });
  });

  it("keeps the scroll position when refreshing the current tab state", async () => {
    const mainContent = setupNavigationDom();
    vi.spyOn(mainContent, "focus").mockImplementation(() => undefined);
    state.view = "shifts";
    mainContent.scrollTop = 80;

    await showView("shifts", { history: "none" });

    expect(mainContent.scrollTop).toBe(80);
  });

  it("normalizes a removed excel view URL to dashboard", () => {
    const mainContent = setupNavigationDom();
    vi.spyOn(mainContent, "focus").mockImplementation(() => undefined);
    document.body.insertAdjacentHTML(
      "beforeend",
      `<aside id="app-sidebar"></aside>
       <button id="sidebar-toggle" type="button"></button>`
    );
    window.history.replaceState({}, "", "/?view=excel");

    initializeNavigation();

    expect(state.view).toBe("dashboard");
  });
});
