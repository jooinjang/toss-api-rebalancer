"""Credentials and tool settings loaded from the environment / .env file."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    toss_client_id: str
    toss_client_secret: str
    toss_base_url: str = "https://openapi.tossinvest.com"
    # Optional pin; if unset it is discovered via GET /api/v1/accounts.
    # With more than one account and no pin, the client refuses to guess.
    toss_account_seq: str | None = None
