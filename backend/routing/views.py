import json
import logging

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import clients
from .planner import plan_trip

ALLOWED_SPACING = {10, 25, 50}

logger = logging.getLogger(__name__)


@require_GET
def health(request):
    return JsonResponse({"status": "ok"})


@require_GET
def geocode(request):
    query = request.GET.get("q", "").strip()
    if not query:
        return JsonResponse({"error": "Pass a place name as ?q=..."}, status=400)
    try:
        return JsonResponse(clients.geocode(query))
    except clients.UpstreamError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    except Exception:
        logger.exception("Geocode failed unexpectedly")
        return JsonResponse(
            {"error": "Geocoding failed unexpectedly. Please retry in a moment."},
            status=502,
        )


@csrf_exempt
@require_POST
def plan(request):
    try:
        body = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Request body must be JSON."}, status=400)

    origin = str(body.get("origin", "")).strip()
    destination = str(body.get("destination", "")).strip()
    departure = str(body.get("departure", "")).strip()
    try:
        load_lb = float(body.get("load_lb", 0))
        spacing = int(body.get("spacing_miles", 25))
    except (TypeError, ValueError):
        return JsonResponse({"error": "load_lb and spacing_miles must be numbers."}, status=400)

    if not origin or not destination or not departure:
        return JsonResponse(
            {"error": "origin, destination and departure are required."}, status=400
        )
    if load_lb < 0 or load_lb > 100_000:
        return JsonResponse({"error": "load_lb looks unrealistic (0-100,000 lb)."}, status=400)
    if spacing not in ALLOWED_SPACING:
        return JsonResponse({"error": "spacing_miles must be 10, 25 or 50."}, status=400)

    try:
        result = plan_trip(origin, destination, departure, load_lb, spacing)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except clients.UpstreamError as exc:
        return JsonResponse(
            {"error": f"{exc}. Please retry in a moment."},
            status=502,
        )
    except Exception:
        # Never leak an HTML 500 to the frontend: it can only show a bare
        # "Failed to fetch" for that. A JSON error at least says to retry.
        logger.exception("Plan failed unexpectedly")
        return JsonResponse(
            {"error": "Planning failed unexpectedly. Please retry in a moment."},
            status=502,
        )
    return JsonResponse(result)
