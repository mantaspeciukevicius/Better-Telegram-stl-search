from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    bot_token: SecretStr
    api_id: int = Field(gt=0)
    api_hash: SecretStr
    owner_id: int = Field(gt=0)
    public_search_user_id: int = Field(default=0, ge=0)
    live_priority_chats: list[str] = Field(default_factory=list, max_length=12)
    data_dir: Path = Path("data")
    session_dir: Path = Path("sessions")
    backup_dir: Path = Path("backups")
    keywords_path: Path = Path("config/keywords.yaml")
    tg_delay: float = Field(2, ge=1, le=60)
    scan_pages: int = Field(3, ge=1, le=20)
    sources_per_job: int = Field(8, ge=1, le=20)
    directory_enabled: bool = True
    watch_interval_hours: int = Field(12, ge=6, le=168)
    storage_limit_bytes: int = Field(50_000_000_000, ge=500_000_000, le=50_000_000_000)
    storage_reserve_bytes: int = Field(1_000_000_000, ge=50_000_000)
    backup_budget_bytes: int = Field(10_000_000_000, ge=0)
    inventory_interval_seconds: int = Field(21600, ge=300, le=86400)
