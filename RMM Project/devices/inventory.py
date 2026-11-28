import json
import math

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .enrollment import agent_secret, agent_transport, digest
from .models import Device

MAX_INVENTORY_BYTES = 512 * 1024
OBJECT_SECTIONS = ("os", "hardware")
LIST_SECTIONS = ("cpus", "disks", "memory", "apps", "printers")


def valid_row(row):
    if not isinstance(row, dict) or len(row) > 12:
        return False
    for value in row.values():
        if value is not None and not isinstance(value, (str, int, float, bool)):
            return False
        if isinstance(value, str) and ("\x00" in value or len(value) > 2000):
            return False
        if isinstance(value, float) and not math.isfinite(value):
            return False
    return all(len(key) <= 64 and "\x00" not in key for key in row)


@csrf_exempt
@require_POST
@never_cache
def upload_inventory(request):
    if not agent_transport(request):
        return JsonResponse({"error": "Agent transport unavailable"}, status=403)
    devices = Device.objects.filter(
        platform=Device.Platform.WINDOWS, agentcredential__digest=digest(agent_secret(request))
    )
    if not devices.exists():
        return JsonResponse({"error": "Invalid device credential"}, status=401)
    body = request.read(MAX_INVENTORY_BYTES + 1)
    if len(body) > MAX_INVENTORY_BYTES:
        return JsonResponse({"error": "Inventory exceeds size limit"}, status=413)
    try:
        inventory = json.loads(body)
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid inventory"}, status=400)
    if (
        not isinstance(inventory, dict)
        or set(inventory) != set(OBJECT_SECTIONS + LIST_SECTIONS)
        or any(not valid_row(inventory[key]) for key in OBJECT_SECTIONS)
        or any(not isinstance(inventory[key], list) or not all(map(valid_row, inventory[key])) for key in LIST_SECTIONS)
    ):
        return JsonResponse({"error": "Invalid inventory"}, status=400)
    if not devices.update(inventory=inventory, inventory_at=timezone.now()):
        return JsonResponse({"error": "Invalid device credential"}, status=401)
    return JsonResponse({"status": "ok"})
