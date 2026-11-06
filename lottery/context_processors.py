from .models import GeofenceEvent


def geofence_alert(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return {"latest_geofence_alert": None}

    latest_event = (
        GeofenceEvent.objects.select_related("bike")
        .order_by("-created_at")
        .first()
    )
    if latest_event is not None and not latest_event.is_inside:
        return {"latest_geofence_alert": latest_event}
    return {"latest_geofence_alert": None}
