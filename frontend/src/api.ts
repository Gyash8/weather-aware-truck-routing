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
  let response: Response;
  try {
    response = await fetch(`${base}/api/plan/`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
      // The backend budgets ~25s per plan, but a sleeping free-tier host
      // can take most of a minute to wake up before that clock starts.
      signal: AbortSignal.timeout(120_000),
    });
  } catch {
    // Network failure, timeout or a dead connection: fetch's own message
    // ("Failed to fetch") tells the driver nothing, so say what to do.
    throw new Error(
      "Could not reach the routing service. It may still be waking up - wait a few seconds and try again.",
    );
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(data.error ?? `Request failed (${response.status}). Is the backend running?`);
  }
  return data as PlanResponse;
}
