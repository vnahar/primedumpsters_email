from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8",
        case_sensitive=False, extra="ignore",
    )

    log_level: str = "INFO"

    google_token_path: str = "credentials/google_token.json"
    gmail_user: str = "me"
    gmail_poll_query: str = "newer_than:7d"

    openai_api_key: str = ""
    openai_classify_model: str = "gpt-4o-mini"
    openai_parse_model: str = "gpt-4o"
    openai_classify_timeout: int = 30
    openai_parse_timeout: int = 90

    zoho_accounts_url: str = "https://accounts.zoho.com"
    zoho_api_url: str = "https://www.zohoapis.com"
    zoho_client_id: str = ""
    zoho_client_secret: str = ""
    zoho_refresh_token: str = ""
    zoho_module_ap_emails: str = "AP_Emails"
    zoho_module_vendors: str = "Vendors"
    unknown_hauler_id: str = ""

    confidence_threshold: float = 0.85
    hauler_fuzzy_threshold: float = 0.90


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
