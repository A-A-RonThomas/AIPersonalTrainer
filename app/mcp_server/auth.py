"""API key check in front of /mcp, needed once it's reachable from the internet."""

import hmac

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

MIN_KEY_LENGTH = 32


class RequireApiKey:
    """Rejects any request without "Authorization: Bearer <key>". There is no exemption for
    local callers: a tunnel such as Tailscale Funnel connects from localhost too."""

    def __init__(self, app: ASGIApp, api_key: str):
        if len(api_key) < MIN_KEY_LENGTH:
            raise ValueError(f"MCP_API_KEY must be at least {MIN_KEY_LENGTH} characters — generate a random one.")
        self._app = app
        self._key = api_key.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not self._authorized(scope):
            response = JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)

    def _authorized(self, scope: Scope) -> bool:
        values = [v for k, v in scope["headers"] if k == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, token = values[0].partition(b" ")
        return scheme.lower() == b"bearer" and hmac.compare_digest(token.strip(), self._key)
