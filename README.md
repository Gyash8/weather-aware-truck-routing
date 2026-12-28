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
| Routing | OSRM public router (`alternatives=3`) | Free, no API key |
| Geocoding | Nominatim (OpenStreetMap) | Free, no API key |
| Weather | Open-Meteo hourly forecast | Free, no API key, mph + inches units |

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

13 unit tests cover the risk thresholds, load rules, recommendation ordering,
checkpoint sampling and unit conversions.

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
    clients.py       Nominatim / OSRM / Open-Meteo clients (stdlib only)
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

- **One weather call per plan.** All checkpoints of all three routes are
  batched into a single Open-Meteo request (it accepts many coordinates),
  instead of one request per checkpoint.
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

Backend: any Python host works (Render, Railway, Fly.io). Start command:

```bash
gunicorn config.wsgi:application --bind 0.0.0.0:$PORT
```

Set `DJANGO_DEBUG=0`, `DJANGO_SECRET_KEY` to a random value and
`DJANGO_ALLOWED_HOSTS` to your backend domain.

## Limitations

- OSRM's public server is a demo service with fair-use limits; a production
  version would self-host OSRM or use a commercial routing API with truck
  restrictions (height, weight, hazmat).
- ETA assumes steady progress along the route; it does not model stops,
  traffic or speed changes in bad weather.
- Open-Meteo forecast resolution is hourly and grid-based; checkpoint weather
  is the nearest forecast hour, not a live observation.
