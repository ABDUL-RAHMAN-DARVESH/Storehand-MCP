"""Settings loaded from environment variables (and a local .env file).

Secrets are held as SecretStr so they never appear in repr() or logs.
"""

from __future__ import annotations

import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_STORE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    # Shopify
    shopify_store: str = Field(default="", description="Store subdomain, e.g. 'my-dev-store'")
    shopify_client_id: str = ""
    shopify_client_secret: SecretStr = SecretStr("")
    shopify_api_version: str = "2026-10"

    # Safety
    storehand_enable_writes: bool = False
    refund_limit: Decimal = Decimal("5000")
    max_price_change_pct: Decimal = Decimal("50")
    confirm_token_ttl_seconds: int = 300
    audit_log_path: str = ""  # empty -> ~/.storehand/audit.log.jsonl
    low_stock_threshold: int = 5

    # Eval
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = ""

    @field_validator("shopify_store")
    @classmethod
    def _normalise_store(cls, v: str) -> str:
        v = v.strip().lower()
        v = v.removeprefix("https://").removeprefix("http://")
        v = v.split("/")[0].removesuffix(".myshopify.com")
        if v and not _STORE_RE.match(v):
            raise ValueError(
                "SHOPIFY_STORE must be the store subdomain, e.g. 'my-dev-store' "
                "for my-dev-store.myshopify.com"
            )
        return v

    @field_validator("audit_log_path")
    @classmethod
    def _default_audit_path(cls, v: str) -> str:
        # MCP clients start the server from an arbitrary working directory, so the
        # default lives in the user's home folder rather than the current directory.
        return v.strip() or str(Path.home() / ".storehand" / "audit.log.jsonl")

    @field_validator("shopify_api_version")
    @classmethod
    def _check_version(cls, v: str) -> str:
        if not re.fullmatch(r"\d{4}-(01|04|07|10)", v):
            raise ValueError("SHOPIFY_API_VERSION must look like 2026-10")
        return v

    @property
    def shop_domain(self) -> str:
        return f"{self.shopify_store}.myshopify.com"

    def missing_shopify_settings(self) -> list[str]:
        missing = []
        if not self.shopify_store:
            missing.append("SHOPIFY_STORE")
        if not self.shopify_client_id:
            missing.append("SHOPIFY_CLIENT_ID")
        if not self.shopify_client_secret.get_secret_value():
            missing.append("SHOPIFY_CLIENT_SECRET")
        return missing


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
