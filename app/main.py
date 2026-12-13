from contextlib import asynccontextmanager

from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings

from app.config import settings
from app.mcp_server.auth import RequireApiKey
from app.mcp_server.server import mcp
from app.routers import exercises, plan, setup, today, weight


def _transport_security() -> TransportSecuritySettings | None:
    """None → SDK default: only localhost Host headers accepted. Set MCP_ALLOWED_HOSTS
    (e.g. "homeserver:8000,homeserver.tailnet-name.ts.net:8000") to serve it over Tailscale."""
    public = settings.mcp_public_host.strip()
    if public and not settings.mcp_api_key:
        raise RuntimeError("MCP_PUBLIC_HOST is set without MCP_API_KEY — refusing to expose /mcp to the internet unprotected.")
    if not settings.mcp_allowed_hosts and not public:
        return None
    hosts = ["127.0.0.1:*", "localhost:*"] + [h.strip() for h in settings.mcp_allowed_hosts.split(",") if h.strip()]
    if public:
        hosts.append(public)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[f"http://{h}" for h in hosts] + [f"https://{h}" for h in hosts]
        + (["https://claude.ai"] if public else []),
    )


mcp_app = mcp.streamable_http_app(transport_security=_transport_security())
if settings.mcp_api_key:
    mcp_app = RequireApiKey(mcp_app, settings.mcp_api_key)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # A mounted sub-app's lifespan never runs, so the MCP session manager is started here.
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="AI Trainer", lifespan=lifespan)

app.include_router(plan.router)
app.include_router(today.router)
app.include_router(setup.router)
app.include_router(weight.router)
app.include_router(exercises.router)

# Last: the MCP app serves /mcp, and a "/" mount matches every path the routers above didn't.
app.mount("/", mcp_app)
