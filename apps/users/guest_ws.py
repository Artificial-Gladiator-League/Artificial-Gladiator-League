"""WebSocket gate for guest accounts: only the lobby, game, spectate, presence and read-only feeds."""
from __future__ import annotations

import re

from django.conf import settings

GUEST_WS_ALLOWED = re.compile(
    r"^/?ws/(notifications/|leaderboard/|presence/|shiri/|games/lobby/|games/\d+/|games/\d+/spectate/)$"
)
# Instant guests: lobby, game, spectate, ShiRi, presence, the read-only leaderboard feed and the pairing socket only.
INSTANT_WS_ALLOWED = re.compile(
    r"^/?ws/(presence/|leaderboard/|shiri/|games/lobby/|games/\d+/|games/\d+/spectate/|instant/)$"
)


class GuestWebSocketGate:
    """Wrap the URLRouter (inside AuthMiddlewareStack) so ``scope['user']`` is already resolved."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            user = scope.get("user")
            if getattr(user, "is_authenticated", False) and getattr(user, "is_guest", False):
                path = scope.get("path", "")
                if getattr(user, "is_instant_guest", False):
                    allowed = INSTANT_WS_ALLOWED.match(path)
                else:
                    allowed = getattr(settings, "GUEST_MODE_ENABLED", False) and GUEST_WS_ALLOWED.match(path)
                if not allowed:
                    await receive()  # websocket.connect
                    await send({"type": "websocket.close", "code": 4403})
                    return
        return await self.inner(scope, receive, send)
