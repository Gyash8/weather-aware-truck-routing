import type { PlanResponse } from "./types";

export interface PlanRequest {
  origin: string;
  destination: string;
  departure: string;
  load_lb: number;
  spacing_miles: number;
}

export async function planTrip(request: PlanRequest): Promise<PlanResponse> {
  const base = import.meta.env.VITE_API_BASE ?? "";
  const response = await fetch(`${base}/api/plan/`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(data.error ?? `Request failed (${response.status}). Is the backend running?`);
  }
  return data as PlanResponse;
}
