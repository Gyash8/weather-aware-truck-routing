import { useEffect, useRef } from "react";
import L from "leaflet";
import "leaflet/dist/leaflet.css";
import "leaflet.heat";
import { RISK_COLORS, ROUTE_COLORS, type PlanResponse } from "../types";

interface Props {
  plan: PlanResponse | null;
  selectedRouteId: number;
  sliderHour: number; // 0..48, drives the heatmap
  showHeatmap: boolean;
  onSelectRoute: (id: number) => void;
}

/** Leaflet map: route lines, ETA checkpoint markers coloured by risk, and a
 * weather heat layer built from every checkpoint's risk at the slider hour. */
export default function MapView({ plan, selectedRouteId, sliderHour, showHeatmap, onSelectRoute }: Props) {
  const containerRef = useRef<HTMLDivElement>(null);
  const mapRef = useRef<L.Map | null>(null);
  const layerRef = useRef<L.LayerGroup | null>(null);

  useEffect(() => {
    if (!containerRef.current || mapRef.current) return;
    const map = L.map(containerRef.current).setView([39.5, -98.35], 4);
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 18,
    }).addTo(map);
    mapRef.current = map;
    layerRef.current = L.layerGroup().addTo(map);
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    const layers = layerRef.current;
    if (!map || !layers) return;
    layers.clearLayers();
    if (!plan) return;

    const bounds: L.LatLngExpression[] = [];

    // Heat layer first so lines and markers stay readable on top.
    if (showHeatmap) {
      const heatPoints: [number, number, number][] = [];
      for (const route of plan.routes) {
        for (const cp of route.checkpoints) {
          const risk = cp.hourly_risk[sliderHour] ?? cp.risk;
          // Weight 0..1; low risk still contributes a faint tint.
          heatPoints.push([cp.lat, cp.lon, 0.15 + risk * 0.22]);
        }
      }
      const heat = (L as unknown as {
        heatLayer: (points: [number, number, number][], options: object) => L.Layer;
      }).heatLayer(heatPoints, {
        radius: 42,
        blur: 28,
        maxZoom: 10,
        gradient: { 0.2: "#2e9e5b", 0.45: "#e3c341", 0.65: "#e07b2a", 0.85: "#d93b2b", 1.0: "#7a1020" },
      });
      heat.addTo(layers);
    }

    for (const route of plan.routes) {
      const selected = route.id === selectedRouteId;
      const line = L.polyline(route.geometry, {
        color: ROUTE_COLORS[route.id % ROUTE_COLORS.length],
        weight: selected ? 6 : 3,
        opacity: selected ? 0.95 : 0.45,
      }).addTo(layers);
      line.on("click", () => onSelectRoute(route.id));
      bounds.push(...route.geometry);

      if (selected) {
        for (const cp of route.checkpoints) {
          L.circleMarker([cp.lat, cp.lon], {
            radius: 6,
            color: "#ffffff",
            weight: 1.5,
            fillColor: RISK_COLORS[cp.risk],
            fillOpacity: 0.95,
          })
            .bindPopup(
              `<strong>${cp.distance_miles.toFixed(0)} mi</strong> · ${cp.risk_label}<br/>` +
              `ETA ${new Date(cp.eta).toLocaleString()}<br/>` +
              `Wind ${cp.wind_mph} mph · Rain ${cp.rain_in_hr} in/hr · Snow ${cp.snow_in_hr} in/hr`,
            )
            .addTo(layers);
        }
      }
    }

    L.marker([plan.origin.lat, plan.origin.lon]).addTo(layers).bindPopup("Origin");
    L.marker([plan.destination.lat, plan.destination.lon]).addTo(layers).bindPopup("Destination");
    if (bounds.length) map.fitBounds(L.latLngBounds(bounds), { padding: [30, 30] });
  }, [plan, selectedRouteId, sliderHour, showHeatmap, onSelectRoute]);

  return <div ref={containerRef} className="map" aria-label="Route map" />;
}
