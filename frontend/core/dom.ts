export const byId = <T extends HTMLElement>(id: string): T => {
  const element = document.getElementById(id);
  if (!element) throw new Error(`Element not found: ${id}`);
  return element as T;
};

export const escapeHtml = (value: unknown): string =>
  String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");

export function showMessage(message: string, kind: "success" | "error" = "success"): void {
  const element = byId<HTMLDivElement>("global-message");
  element.textContent = message;
  element.className =
    kind === "success"
      ? "mb-4 whitespace-pre-line rounded-md border border-emerald-300 bg-emerald-50 px-4 py-3 text-sm text-emerald-900"
      : "mb-4 whitespace-pre-line rounded-md border border-red-300 bg-red-50 px-4 py-3 text-sm text-red-900";
  element.hidden = false;
}

export function setInlineError(id: string, message: string): void {
  const element = byId<HTMLElement>(id);
  element.textContent = message;
  element.classList.toggle("hidden", !message);
}

export function formDataObject(form: HTMLFormElement): Record<string, FormDataEntryValue> {
  return Object.fromEntries(new FormData(form).entries());
}

export function datesBetween(start: string, end: string): string[] {
  const dates: string[] = [];
  const current = new Date(`${start}T00:00:00Z`);
  const final = new Date(`${end}T00:00:00Z`);
  while (current <= final) {
    dates.push(current.toISOString().slice(0, 10));
    current.setUTCDate(current.getUTCDate() + 1);
  }
  return dates;
}

export const clone = <T>(value: T): T => structuredClone(value);
