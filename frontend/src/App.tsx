import { useMemo, useState } from "react";
import { planTrip } from "./api";
import MapView from "./components/MapView";
import { RISK_COLORS, RISK_LABELS, ROUTE_COLORS, type PlanResponse } from "./types";

const PRESET_CITIES = [
  "Dallas, TX", "Houston, TX", "Chicago, IL", "Denver, CO", "Kansas City, MO",
  "Atlanta, GA", "Nashville, TN", "Phoenix, AZ", "Salt Lake City, UT", "St. Louis, MO",
];

function defaultDeparture(): string {
  const date = new Date(Date.now() + 60 * 60 * 1000);
  date.setMinutes(0, 0, 0);
  // Value for <input type="datetime-local"> in local time.
  const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 16);
}

function formatDuration(seconds: number): string {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.round((seconds % 3600) / 60);
  return `${hours}h ${minutes}m`;
}

export default function App() {
  const [origin, setOrigin] = useState("Dallas, TX");
  const [destination, setDestination] = useState("Houston, TX");
  const [departure, setDeparture] = useState(defaultDeparture);
  const [loadLb, setLoadLb] = useState(35000);
  const [spacing, setSpacing] = useState(25);
  const [plan, setPlan] = useState<PlanResponse | null>(null);
  const [selectedRouteId, setSelectedRouteId] = useState(0);
  const [sliderHour, setSliderHour] = useState(0);
  const [showHeatmap, setShowHeatmap] = useState(true);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const selectedRoute = useMemo(
    () => plan?.routes.find((r) => r.id === selectedRouteId) ?? plan?.routes[0],
    [plan, selectedRouteId],
  );

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    setLoading(true);
    setError(null);
    try {
      const result = await planTrip({
        origin,
        destination,
        departure: new Date(departure).toISOString(),
        load_lb: loadLb,
        spacing_miles: spacing,
      });
      setPlan(result);
      setSelectedRouteId(result.recommended_route_id);
      setSliderHour(0);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Something went wrong.");
    } finally {
      setLoading(false);
    }
  }

  const sliderTime = plan
    ? new Date(new Date(plan.departure).getTime() + sliderHour * 3600_000)
    : null;

  return (
    <div className="app">
      <header>
        <h1>Weather-Aware Truck Routing</h1>
        <p>Pick the safest route for the load, not just the fastest one.</p>
      </header>

      <form className="panel form" onSubmit={onSubmit}>
        <label>
          Origin
          <input list="cities" value={origin} onChange={(e) => setOrigin(e.target.value)} required />
        </label>
        <label>
          Destination
          <input list="cities" value={destination} onChange={(e) => setDestination(e.target.value)} required />
        </label>
        <datalist id="cities">
          {PRESET_CITIES.map((city) => <option key={city} value={city} />)}
        </datalist>
        <label>
          Departure
          <input type="datetime-local" value={departure} onChange={(e) => setDeparture(e.target.value)} required />
        </label>
        <label>
          Load weight (lb)
          <input type="number" min={0} max={100000} step={500} value={loadLb}
            onChange={(e) => setLoadLb(Number(e.target.value))} required />
        </label>
        <label>
          Weather checkpoints
          <select value={spacing} onChange={(e) => setSpacing(Number(e.target.value))}>
            <option value={10}>Every 10 miles</option>
            <option value={25}>Every 25 miles</option>
            <option value={50}>Every 50 miles</option>
          </select>
        </label>
        <button type="submit" disabled={loading}>
          {loading ? "Planning routes..." : "Plan safest route"}
        </button>
      </form>

      {error && <div className="panel error" role="alert">{error}</div>}
      {plan?.warnings.map((warning) => (
        <div key={warning} className="panel warning" role="alert">⚠ {warning}</div>
      ))}

      <div className="layout">
        <section className="panel map-panel">
          <MapView plan={plan} selectedRouteId={selectedRouteId} sliderHour={sliderHour}
            showHeatmap={showHeatmap} onSelectRoute={setSelectedRouteId} />
          <div className="slider-row">
            <label htmlFor="forecast-slider">
              Weather heatmap: {sliderTime ? sliderTime.toLocaleString() : "plan a route first"}
              {plan && ` (+${sliderHour}h)`}
            </label>
            <input id="forecast-slider" type="range" min={0} max={48} step={1}
              value={sliderHour} disabled={!plan}
              onChange={(e) => setSliderHour(Number(e.target.value))} />
            <label className="toggle">
              <input type="checkbox" checked={showHeatmap}
                onChange={(e) => setShowHeatmap(e.target.checked)} /> Heatmap
            </label>
          </div>
          <div className="legend">
            {RISK_LABELS.map((label, i) => (
              <span key={label}><i style={{ background: RISK_COLORS[i] }} />{label}</span>
            ))}
          </div>
        </section>

        <aside className="routes">
          {!plan && (
            <div className="panel">
              <h2>How it works</h2>
              <p>Enter a trip and the planner fetches three driving routes, samples the
              forecast at checkpoints along each one using your estimated arrival time,
              scores wind, rain and snow against the load rules, and recommends the
              route with the fewest severe-weather miles.</p>
            </div>
          )}
          {plan && (
            <div className="panel recommendation">
              <h2>Recommended: {plan.routes[plan.recommended_route_id].name}</h2>
              <p>{plan.recommendation_reason}</p>
            </div>
          )}
          {plan?.routes.map((route) => (
            <button key={route.id} type="button"
              className={`panel route-card ${route.id === selectedRouteId ? "selected" : ""}`}
              onClick={() => setSelectedRouteId(route.id)}>
              <h3>
                <i className="route-dot" style={{ background: ROUTE_COLORS[route.id % 3] }} />
                {route.name}
                {route.id === plan.recommended_route_id && <span className="badge">Recommended</span>}
                {route.variant && <span className="badge muted">Variant</span>}
              </h3>
              <dl>
                <div><dt>Distance</dt><dd>{route.summary.distance_miles} mi</dd></div>
                <div><dt>Drive time</dt><dd>{formatDuration(route.summary.duration_seconds)}</dd></div>
                <div><dt>Severe miles</dt><dd>{route.summary.severe_miles}</dd></div>
                <div><dt>No Travel miles</dt><dd>{route.summary.no_travel_miles}</dd></div>
                <div><dt>High miles</dt><dd>{route.summary.high_miles}</dd></div>
                <div><dt>Average risk</dt><dd>{route.summary.average_risk} / 4</dd></div>
                <div><dt>Worst checkpoint</dt><dd>{RISK_LABELS[route.summary.worst_risk]}</dd></div>
              </dl>
            </button>
          ))}
        </aside>
      </div>

      {selectedRoute && (
        <section className="panel">
          <h2>{selectedRoute.name} checkpoints (every {plan?.spacing_miles} miles)</h2>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Mile</th><th>ETA</th><th>Wind (mph)</th><th>Rain (in/hr)</th>
                  <th>Snow (in/hr)</th><th>Risk</th></tr>
              </thead>
              <tbody>
                {selectedRoute.checkpoints.map((cp, i) => (
                  <tr key={i}>
                    <td>{cp.distance_miles.toFixed(0)}</td>
                    <td>{new Date(cp.eta).toLocaleString()}</td>
                    <td>{cp.wind_mph}</td>
                    <td>{cp.rain_in_hr}</td>
                    <td>{cp.snow_in_hr}</td>
                    <td><span className="risk-pill" style={{ background: RISK_COLORS[cp.risk] }}>
                      {cp.risk_label}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      <footer>
        Routes: OSRM · Places: OpenStreetMap Nominatim · Weather: Open-Meteo.
        Forecast guidance only - always check official conditions before driving.
      </footer>
    </div>
  );
}
