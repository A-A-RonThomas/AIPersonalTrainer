from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    hevy_api_key: str
    garmin_api_key: str = ""  # optional — without it, planning runs on Hevy data and notes alone
    garmin_profile: str = ""  # exercise profile whose owner wears the Garmin; others get no recovery data
    # Comma-separated host[:port] values allowed to reach /mcp besides localhost — empty means localhost only.
    mcp_allowed_hosts: str = ""
    # When set, every /mcp request needs "Authorization: Bearer <key>".
    mcp_api_key: str = ""
    # Hostname /mcp is published to the internet under, e.g. by Tailscale Funnel. Requires mcp_api_key.
    mcp_public_host: str = ""
    # Optional JSON file overriding the prescription limits in app/engine/limits.py.
    limits_file: str = ""

    # "ignore" so a leftover ANTHROPIC_API_KEY in an older .env doesn't fail startup.
    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
