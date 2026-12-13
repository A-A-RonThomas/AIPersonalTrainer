from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    hevy_api_key: str
    garmin_api_key: str = ""  # optional — without it, planning runs on Hevy data and notes alone
    garmin_profile: str = ""  # exercise profile whose owner wears the Garmin; others get no recovery data
    # Comma-separated host[:port] values allowed to reach /mcp besides localhost — empty means localhost only.
    mcp_allowed_hosts: str = ""

    # "ignore" so a leftover ANTHROPIC_API_KEY in an older .env doesn't fail startup.
    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
