from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MT_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    data_dir: Path = Path("data")
    apple_profile_dir: Path = Path("data/apple-browser-profile")
    yandex_token: SecretStr | None = None
    apple_developer_token: SecretStr | None = None
    apple_user_token: SecretStr | None = None
    apple_auth_mode: Literal["official", "web"] = "web"

    @field_validator("yandex_token", "apple_developer_token", "apple_user_token", mode="before")
    @classmethod
    def empty_secret_is_missing(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value
