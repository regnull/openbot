"""Discord channel status endpoint."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from openbot.api.deps import get_services
from openbot.services import Services

router = APIRouter(prefix="/channels/discord", tags=["discord"])


@router.get("/status")
async def discord_status(services: Services = Depends(get_services)):
    """Return Discord channel configuration and Gateway connection status."""
    gateway = services._discord_gateway
    listener = services._discord_listener
    return {
        "configured": services.settings.discord_bot_token is not None,
        "require_mention": services.settings.discord_require_mention,
        "allowed_channel_ids": services.settings.discord_allowed_channel_ids,
        "gateway_running": bool(gateway is not None and gateway._running),
        "gateway_connected": bool(gateway is not None and gateway._connected),
        "bot_user_id": gateway._bot_user_id if gateway is not None else None,
        "bot_username": gateway._bot_username if gateway is not None else None,
        "delivery_running": bool(listener is not None and listener._running),
    }
