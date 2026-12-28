# Weather-Aware Truck Routing

A React + Django web app that helps a truck driver choose the safest route
based on **weather, load weight and travel time**.

Enter an origin, destination, departure time and load weight. The app fetches
three driving routes, samples the hourly forecast at checkpoints every
10 / 25 / 50 miles using the truck's estimated arrival time at each
checkpoint, scores wind, rain and snow against the risk and load rules, and
recommends the route with the fewest severe-weather miles. A map shows all
routes, checkpoints and ETAs, plus a weather heatmap along the corridor with
a 0-48 hour forecast slider.

## Tech stack

| Layer | Choice | Why |
|---|---|---|
| Backend | Django 5 (plain `JsonResponse`, no DRF) | Small API surface, one dependency |
| Frontend | React 18 + TypeScript + Vite | Fast dev server, typed API contract |
| Map | Leaflet + OpenStreetMap tiles, leaflet.heat | Free, no API key |
| Routing | OSRM public router, falling back to routing.openstreetmap.de, then Valhalla | Free, no API key; survives one provider rate-limiting |
| Geocoding | Nominatim (OpenStreetMap) | Free, no API key |
| Weather | Open-Meteo hourly forecast, falling back to MET Norway | Free, no API key |

No API keys are required anywhere.

## Risk rules

| Condition | Low | Moderate | High | Severe | No Travel |
|---|---|---|---|---|---|
| Wind (mph) | <25 | 25-34 | 35-44 | 45-54 | >=55 |
| Rain (in/hr) | <0.10 | 0.10-0.25 | 0.25-0.50 | 0.50-1.00 | >1.00 |
| Snow (in/hr) | <0.5 | 0.5-1.0 | 1.0-2.0 | 2.0-3.0 | >3.0 |

Load rules: >=55 mph is No Travel for any load; 45-54 mph with a load over
30,000 lb is No Travel; 35-44 mph with a load over 40,000 lb is Severe.

Recommendation order: fewest Severe miles, fewest High miles, lowest average
risk, shortest travel time. No Travel miles count together with Severe miles
so a route can never win by hiding its worst stretch.

## Run locally

You need Python 3.11+ and Node 18+.

### Backend (terminal 1)

Windows (PowerShell):

```powershell
cd backend
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python manage.py runserver
```

macOS / Linux:

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python manage.py runserver
```

The API is now at http://127.0.0.1:8000/api/health/

### Frontend (terminal 2)

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:5173 - Vite proxies `/api` to the Django server, so no
CORS or environment setup is needed for local development.

### Tests

```bash
cd backend
python manage.py test routing
```

43 unit tests cover the risk thresholds, load rules, recommendation ordering,
checkpoint sampling, unit conversions, provider fallbacks, plan caching,
weather deduplication, the plan deadline and JSON error responses.

## API

`POST /api/plan/`

```json
{
  "origin": "Dallas, TX",
  "destination": "Houston, TX",
  "departure": "2026-12-29T14:00:00Z",
  "load_lb": 35000,
  "spacing_miles": 25
}
```

Returns the geocoded endpoints, three routes (geometry, checkpoints with ETA,
weather, risk and a 49-point hourly risk series for the heatmap slider,
summary), the recommended route id with a plain-English reason, and load /
No Travel warnings.

`GET /api/geocode/?q=Dallas` resolves a place name. `GET /api/health/` is a
liveness check.

## Project structure

```
backend/
  config/            Django settings, root URLs, WSGI/ASGI
  routing/
    risk.py          Risk thresholds, load rules, recommendation ordering
    geo.py           Haversine distance, checkpoint sampling
    clients.py       Geocoding / routing / weather clients with provider fallbacks (stdlib only)
    planner.py       Orchestration: routes -> checkpoints -> weather -> ranking
    views.py         /api/plan/, /api/geocode/, /api/health/
    tests.py         Unit tests for the logic above
frontend/
  src/
    App.tsx          Form, route cards, checkpoint table, forecast slider
    components/MapView.tsx   Leaflet map, markers, heat layer
    api.ts, types.ts Typed API client and response contract
```

## Design notes

- **Provider fallback chains.** The free public APIs rate-limit by IP, and
  shared hosting IPs hit those limits often. Routing tries OSRM, then the
  OSRM-compatible routing.openstreetmap.de, then Valhalla; weather tries
  Open-Meteo, then MET Norway. A provider that just failed is skipped for
  five minutes, and error messages name the provider that failed.
- **One weather fetch per plan, deduplicated and chunked.** Checkpoints
  from all three routes are deduplicated onto a 0.1-degree grid (the routes
  overlap along a shared corridor, and forecasts are grid data anyway),
  then fetched from Open-Meteo in parallel chunks of 50 points, limited to
  the days the plan can touch. On the MET Norway fallback, grid cells are
  fetched in parallel and cached.
- **A hard plan deadline.** Building a plan has a 25-second budget.
  Per-attempt upstream timeouts are short (8s, one retry), variant routes
  and weather chunks run in parallel, and every timeout/backoff shrinks to
  fit the remaining budget. If time runs short, optional variant routes
  are skipped instead of failing the plan, and the API always answers with
  JSON - a plan, a cached plan, or an error - never a dropped connection.
  Route geometry is also downsampled to 800 points in the response, which
  keeps long-trip payloads small.
- **Cached plans, stale on error.** Plans are cached for 30 minutes; if
  every provider is failing and an earlier plan for the same trip exists,
  it is served with a warning instead of an error.
- **ETA-based weather.** A checkpoint's forecast hour is chosen by the
  truck's estimated arrival there (steady-progress assumption), not by the
  departure time - weather moves, and so does the truck.
- **Three routes, always.** OSRM sometimes returns fewer than three
  alternatives; the planner tops up with detours via offset waypoints and
  labels them "Variant" in the UI.
- **Heatmap without refetching.** The backend returns each checkpoint's risk
  for departure +0..48h, so the slider re-renders instantly from data already
  on the page.
- **Pure logic modules.** `risk.py` and `geo.py` have no Django or network
  dependencies, which keeps the scoring rules trivially testable.

## Deployment

Frontend: `npm run build` in `frontend/`, deploy `frontend/dist` to Vercel or
Netlify, and set `VITE_API_BASE` to the backend URL at build time.

Backend: any Python host works (Render, Railway, Fly.io). Start command
(also in `backend/Procfile`):

```bash
gunicorn config.wsgi:application --bind 0.0.0.0:$PORT --timeout 120 --workers 1 --threads 4
```

The 120s worker timeout is only a safety net for cold starts and slow
free-tier hosts; the app itself budgets 25s per plan (see Design notes)
and does not rely on it.

Set `DJANGO_DEBUG=0`, `DJANGO_SECRET_KEY` to a random value and
`DJANGO_ALLOWED_HOSTS` to your backend domain.

## Limitations

- The public routing/weather servers are demo-grade services with fair-use
  limits; the fallback chains ride out one provider rate-limiting, but a
  production version would self-host OSRM/Valhalla or use a commercial API
  with truck restrictions (height, weight, hazmat).
- ETA assumes steady progress along the route; it does not model stops,
  traffic or speed changes in bad weather.
- Forecast resolution is hourly and grid-based; checkpoint weather is the
  nearest forecast hour, not a live observation. On the MET Norway fallback,
  snowfall is water-equivalent precipitation, which understates fluffy snow.
