from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    hevy_api_key: str
    # Comma-separated host[:port] values allowed to reach /mcp besides localhost — empty means localhost only.
    mcp_allowed_hosts: str = ""

    # "ignore" so a leftover ANTHROPIC_API_KEY in an older .env doesn't fail startup.
    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
