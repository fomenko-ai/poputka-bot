from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    UrlConstraints,
    field_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from poputka.domain.documents import DocumentLinks, validate_document_url

type DocumentUrl = Annotated[
    HttpUrl,
    UrlConstraints(allowed_schemes=["https"], max_length=1000, preserve_empty_path=True),
]


class VkSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: SecretStr = Field(min_length=1, repr=False)
    group_id: int = Field(gt=0)
    owner_id: int = Field(gt=0)

    @field_validator("token")
    @classmethod
    def nonblank_token(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("Укажите токен сообщества ВК")
        return value


class CarrierSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    privacy_policy_url: DocumentUrl
    info_url: DocumentUrl
    terms_url: DocumentUrl

    @field_validator("privacy_policy_url", "info_url", "terms_url", mode="before")
    @classmethod
    def document_url(cls, value: object) -> object:
        # Reject unsafe raw input before URL normalization can hide it.
        if isinstance(value, (str, HttpUrl)):
            validate_document_url(str(value))
        return value

    @property
    def documents(self) -> DocumentLinks:
        return DocumentLinks(str(self.privacy_policy_url), str(self.info_url), str(self.terms_url))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_nested_delimiter="__", extra="ignore", case_sensitive=False
    )

    vk: VkSettings
    carrier: CarrierSettings
    app_name: str = "PoputkaBot"
    app_language: str = "ru"
    tz: str = "Europe/Moscow"
    enabled_adapters: str = "vk"
    database_url: str = "sqlite+aiosqlite:////data/poputka.db"
    log_level: str = "INFO"
    pricing_mode: str = "manual"
    backup_hours: int = Field(default=24, ge=1, le=168)
    backup_keep_days: int = Field(default=7, ge=1, le=30)
    offer_minutes: int = Field(default=15, ge=1, le=1440)
    nominatim_url: str = ""
    nominatim_user_agent: str = "PoputkaBot/0.1"

    @field_validator("nominatim_url")
    @classmethod
    def geocoder_url(cls, value: str) -> str:
        if value:
            validate_document_url(value)
        return value.rstrip("/")

    @field_validator("tz")
    @classmethod
    def timezone_exists(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("enabled_adapters")
    @classmethod
    def only_vk(cls, value: str) -> str:
        if value != "vk":
            raise ValueError("В MVP доступен только адаптер vk")
        return value

    @field_validator("app_language")
    @classmethod
    def only_ru(cls, value: str) -> str:
        if value != "ru":
            raise ValueError("В MVP поддерживается русский язык")
        return value

    @field_validator("pricing_mode")
    @classmethod
    def pricing(cls, value: str) -> str:
        if value not in {"manual", "estimate"}:
            raise ValueError("PRICING_MODE: manual или estimate")
        return value

    @field_validator("log_level")
    @classmethod
    def loglevel(cls, value: str) -> str:
        if value not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ValueError("Неизвестный уровень логирования")
        return value

    @field_validator("database_url")
    @classmethod
    def sqlite_only(cls, value: str) -> str:
        url = make_url(value)
        if url.drivername != "sqlite+aiosqlite" or not url.database or url.database == ":memory:":
            raise ValueError("Требуется файловая SQLite с драйвером aiosqlite")
        if url.query:
            raise ValueError("Параметры URI SQLite не поддерживаются")
        return value

    @property
    def database_path(self) -> Path:
        return Path(make_url(self.database_url).database or "").resolve()
