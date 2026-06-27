import { byId } from "./dom";
import { hasDirtyDrafts, resetDirtyDrafts } from "./draft";
import {
  loadPersistedUi,
  persistUi,
  readUrlState,
  state,
  writeUrlState,
  type ViewName
} from "./state";

function normalizeView(view: string | undefined): ViewName {
  return document.querySelector(`[data-view="${CSS.escape(view || "")}"]`)
    ? (view as ViewName)
    : "dashboard";
}

export async function confirmDiscardDrafts(): Promise<boolean> {
  if (!hasDirtyDrafts()) return true;
  const dialog = byId<HTMLDialogElement>("unsaved-dialog");
  const discard = byId<HTMLButtonElement>("unsaved-discard");
  const cancel = byId<HTMLButtonElement>("unsaved-cancel");
  return new Promise((resolve) => {
    const finish = (accepted: boolean) => {
      discard.removeEventListener("click", accept);
      cancel.removeEventListener("click", reject);
      dialog.removeEventListener("cancel", onCancel);
      dialog.close();
      if (accepted) resetDirtyDrafts();
      resolve(accepted);
    };
    const accept = () => finish(true);
    const reject = () => finish(false);
    const onCancel = (event: Event) => {
      event.preventDefault();
      finish(false);
    };
    discard.addEventListener("click", accept);
    cancel.addEventListener("click", reject);
    dialog.addEventListener("cancel", onCancel);
    dialog.showModal();
    cancel.focus();
  });
}

export async function showView(
  view: ViewName,
  options: { history?: "push" | "replace" | "none"; force?: boolean } = {}
): Promise<boolean> {
  if (!options.force && view !== state.view && !(await confirmDiscardDrafts())) return false;
  const viewChanged = view !== state.view;
  state.view = view;
  document.querySelectorAll<HTMLButtonElement>("[data-view]").forEach((button) => {
    const active = button.dataset.view === view;
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-current", active ? "page" : "false");
  });
  document.querySelectorAll<HTMLElement>("[data-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.panel !== view;
  });
  persistUi({ view });
  if (options.history !== "none") {
    writeUrlState({ view }, options.history || "push");
  }
  const mainContent = byId<HTMLElement>("main-content");
  if (viewChanged || options.force) {
    mainContent.scrollTop = 0;
  }
  mainContent.focus({ preventScroll: true });
  return true;
}

export function initializeNavigation(): void {
  const restored = { ...loadPersistedUi(), ...readUrlState() };
  const initialView = normalizeView(restored.view);
  void showView(initialView, { history: "replace", force: true });
  document.querySelectorAll<HTMLButtonElement>("[data-view]").forEach((button) => {
    button.addEventListener("click", () => {
      void showView(button.dataset.view as ViewName);
    });
  });
  const sidebar = byId<HTMLElement>("app-sidebar");
  const toggle = byId<HTMLButtonElement>("sidebar-toggle");
  const collapsed = Boolean(restored.sidebarCollapsed);
  sidebar.classList.toggle("is-collapsed", collapsed);
  toggle.setAttribute("aria-expanded", String(!collapsed));
  toggle.addEventListener("click", () => {
    const nextCollapsed = !sidebar.classList.contains("is-collapsed");
    sidebar.classList.toggle("is-collapsed", nextCollapsed);
    toggle.setAttribute("aria-expanded", String(!nextCollapsed));
    persistUi({ sidebarCollapsed: nextCollapsed });
  });
  window.addEventListener("popstate", () => {
    void (async () => {
      const target = readUrlState();
      const next = normalizeView(target.view);
      const sameViewStateChanged =
        next === state.view &&
        (target.periodId !== (state.period?.id || undefined) ||
          target.versionId !== (state.version?.id || undefined));
      if (sameViewStateChanged && !(await confirmDiscardDrafts())) {
        writeUrlState(
          {
            view: state.view,
            periodId: state.period?.id,
            versionId: state.version?.id
          },
          "push"
        );
        return;
      }
      const changed = await showView(next, { history: "none" });
      if (!changed) {
        writeUrlState(
          {
            view: state.view,
            periodId: state.period?.id,
            versionId: state.version?.id
          },
          "push"
        );
        return;
      }
      window.dispatchEvent(
        new CustomEvent("shiftplanner:urlstate", { detail: target })
      );
    })();
  });
  window.addEventListener("beforeunload", (event) => {
    if (!hasDirtyDrafts()) return;
    event.preventDefault();
  });
}
