import base64
import hashlib
import hmac
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MM_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    env: Literal["development", "test", "production"] = "development"
    database_url: str = "sqlite+aiosqlite:///./modelmesh.db"
    redis_url: str = ""
    secret: str = Field(repr=False)
    admin_user: str = Field("admin", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$")
    admin_password: str = Field(repr=False)
    demo: bool = False
    allowed_origins: str = ""
    cors_origins: str = ""
    metrics_token: str = ""
    trace_endpoint: str = ""
    semantic_cache: bool = False
    cache_entries: int = Field(256, ge=1, le=10_000)
    max_body_bytes: int = 2_097_152
    deadline_seconds: float = 60
    registry_limit: int = 500

    @model_validator(mode="after")
    def validate_deployment(self):
        if len(self.secret) < 32 or not 12 <= len(self.admin_password) <= 256:
            raise ValueError(
                "MM_SECRET needs at least 32 characters and MM_ADMIN_PASSWORD needs 12–256"
            )
        if self.env == "production" and (
            not self.redis_url
            or not self.database_url.startswith("postgresql+asyncpg:")
            or not self.metrics_token
            or self.demo
        ):
            raise ValueError("Production requires PostgreSQL, Redis, and a metrics token")
        if not 2 <= self.deadline_seconds <= 600 or not 1024 <= self.max_body_bytes <= 16_777_216:
            raise ValueError("Invalid deadline or body size")
        if self.semantic_cache and not self.database_url.startswith("postgresql+asyncpg:"):
            raise ValueError("Semantic caching requires PostgreSQL with pgvector")
        return self

    def digest(self, purpose: str, value: str) -> str:
        return hmac.new(self.secret.encode(), f"{purpose}:{value}".encode(), "sha256").hexdigest()

    def cipher(self, purpose: str = "provider") -> Fernet:
        key = hashlib.sha256(f"modelmesh/{purpose}/{self.secret}".encode()).digest()
        return Fernet(base64.urlsafe_b64encode(key))
