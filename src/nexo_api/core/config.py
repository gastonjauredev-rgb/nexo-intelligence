from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class RedisSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXO_REDIS_",
        env_file=Path(__file__).resolve().parents[3] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    host: str = Field(default="127.0.0.1", pattern=r"^[a-zA-Z0-9.-]+$")
    port: int = Field(default=6379, ge=1, le=65535)
    timeout: float = Field(default=3, gt=0, allow_inf_nan=False)


class ApprovalSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXO_APPROVAL_", env_file=RedisSettings.model_config["env_file"],
        env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True,
    )

    token: SecretStr | None = None


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXO_WORKER_", env_file=RedisSettings.model_config["env_file"],
        env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True,
    )

    concurrency: int = Field(default=5, ge=1, le=64)
    timeout: float = Field(default=90, gt=0, allow_inf_nan=False)
    reconcile_interval: float = Field(default=5, ge=0.1, allow_inf_nan=False)
