export interface Checkpoint {
  lat: number;
  lon: number;
  distance_miles: number;
  eta: string;
  wind_mph: number;
  rain_in_hr: number;
  snow_in_hr: number;
  risk: number; // 0 Low .. 4 No Travel
  risk_label: string;
  hourly_risk: number[]; // risk at departure + 0..48h, for the heatmap slider
}

export interface RouteSummary {
  distance_miles: number;
  duration_seconds: number;
  severe_miles: number;
  no_travel_miles: number;
  high_miles: number;
  average_risk: number;
  worst_risk: number;
}

export interface RouteOption {
  id: number;
  name: string;
  variant: boolean;
  geometry: [number, number][];
  checkpoints: Checkpoint[];
  summary: RouteSummary;
}

export interface PlanResponse {
  origin: { name: string; lat: number; lon: number };
  destination: { name: string; lat: number; lon: number };
  departure: string;
  load_lb: number;
  spacing_miles: number;
  routes: RouteOption[];
  recommended_route_id: number;
  recommendation_reason: string;
  warnings: string[];
}

export const RISK_LABELS = ["Low", "Moderate", "High", "Severe", "No Travel"];
export const RISK_COLORS = ["#2e9e5b", "#e3c341", "#e07b2a", "#d93b2b", "#7a1020"];
export const ROUTE_COLORS = ["#2563eb", "#9333ea", "#0f766e"];
