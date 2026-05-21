from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # deployment
    app_dir: Path = Path("/opt/ap-pipeline")
    log_level: str = "INFO"
    tz: str = "America/Chicago"

    # postgres
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_name: str = "ap_pipeline"
    db_user: str = "ap_pipeline"
    db_password: str = ""

    # gmail / drive
    google_client_secret: Path = Path("credentials/google_client_secret.json")
    google_token_path: Path = Path("credentials/google_token.json")
    gmail_user: str = "me"
    gmail_poll_query: str = ""
    gmail_poll_interval_seconds: int = 120
    gmail_batch_size: int = 25
    drive_hauler_invoices_folder_id: str = ""
    drive_credit_memos_folder_id: str = ""

    # openai
    openai_api_key: str = ""
    openai_classify_model: str = "gpt-4o-mini"
    openai_parse_model: str = "gpt-4o"
    openai_classify_timeout: int = 30
    openai_parse_timeout: int = 90

    # zoho
    zoho_accounts_url: str = "https://accounts.zoho.com"
    zoho_api_url: str = "https://www.zohoapis.com"
    zoho_client_id: str = ""
    zoho_client_secret: str = ""
    zoho_refresh_token: str = ""
    zoho_module_hauler_invoice: str = "Hauler_Invoice"
    zoho_module_credit_memo: str = "Credit_Memo"
    zoho_module_hauler_payments: str = "Hauler_Payments"
    zoho_module_vendors: str = "Vendors"
    zoho_add_payment_request_transition_id: str = ""
    zoho_blueprint_auto_fires: bool = False
    unknown_hauler_id: str = ""

    # slack
    slack_webhook_payments_team: str = ""
    slack_webhook_ap_automation: str = ""

    # forwarding
    hauler_agreement_forward_to: str = ""

    # pipeline tuning
    confidence_threshold: float = 0.85
    hauler_fuzzy_threshold: float = 0.90
    max_attempts: int = 5
    heartbeat_stale_minutes: int = 120
    worker_idle_sleep_seconds: int = 5
    monitor_interval_seconds: int = 300

    @property
    def dsn(self) -> str:
        return (
            f"postgresql://{self.db_user}:{self.db_password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    @property
    def vendors_cache_path(self) -> Path:
        return self.app_dir / "cache" / "vendors.json"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
