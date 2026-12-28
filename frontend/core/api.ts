import type { BatchErrorDetail } from "./types";

export class ApiRequestError extends Error {
  payload: Record<string, unknown>;
  details: BatchErrorDetail[];

  constructor(message: string, payload: Record<string, unknown>) {
    super(message);
    this.payload = payload;
    this.details = Array.isArray(payload.details)
      ? (payload.details as BatchErrorDetail[])
      : [];
  }
}

let writes = 0;
export const hasPendingWrites = () => writes > 0;

export async function api<T>(url: string, options: RequestInit = {}): Promise<T> {
  if (!options.method || options.method === "GET" || url.startsWith("/api/maintenance/")) {
    return request<T>(url, options);
  }
  writes++;
  window.dispatchEvent(new Event("shiftplanner:writing"));
  try {
    return await request<T>(url, options);
  } finally {
    writes--;
    window.dispatchEvent(new Event("shiftplanner:writing"));
  }
}

async function request<T>(url: string, options: RequestInit): Promise<T> {
  const response = await fetch(url, {
    ...options,
    headers: {
      ...(options.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...options.headers
    }
  });
  const payload = await response.json().catch(() => ({ error: "応答を解析できません" }));
  if (!response.ok) {
    const details = Array.isArray(payload.details)
      ? payload.details
          .map((item: BatchErrorDetail) => item.message || JSON.stringify(item))
          .join("\n")
      : "";
    const errors = Array.isArray(payload.errors)
      ? payload.errors.map((item: unknown) => String(item)).join("\n")
      : "";
    const message =
      details || errors || payload.error || payload.message || "処理に失敗しました";
    throw new ApiRequestError(message, payload as Record<string, unknown>);
  }
  if (options.method && options.method !== "GET" &&
      /^\/api\/(employees|capabilities|part-time-patterns|shift-types|staffing|periods|versions|excel|settings|sync\/pull|backups\/restore)/.test(url) &&
      !/\/(diagnose|diagnostic-jobs|generate-jobs|precheck)$/.test(url)) {
    window.dispatchEvent(new Event("shiftplanner:inputs-saved"));
  }
  return payload as T;
}
