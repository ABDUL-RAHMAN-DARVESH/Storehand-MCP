from decimal import Decimal

import pytest
from pydantic import ValidationError

from storehand_mcp.config import Settings


def make(**kw) -> Settings:
    # _env_file=None keeps a developer's real .env out of the tests
    return Settings(_env_file=None, **kw)


def test_defaults_are_safe():
    s = make()
    assert s.storehand_enable_writes is False
    assert s.refund_limit == Decimal("5000")
    assert s.shopify_api_version == "2026-10"


@pytest.mark.parametrize(
    "raw", ["my-store", "MY-STORE", "my-store.myshopify.com", "https://my-store.myshopify.com/"]
)
def test_store_is_normalised(raw):
    assert make(shopify_store=raw).shopify_store == "my-store"


def test_bad_store_rejected():
    with pytest.raises(ValidationError):
        make(shopify_store="evil.com/../x y")


def test_audit_log_defaults_to_home_folder():
    from pathlib import Path

    assert make().audit_log_path == str(Path.home() / ".storehand" / "audit.log.jsonl")
    assert make(audit_log_path="x/audit.jsonl").audit_log_path == "x/audit.jsonl"


def test_audit_log_creates_folder(tmp_path):
    from storehand_mcp import audit

    target = tmp_path / "new" / "dir" / "audit.jsonl"
    audit.record(str(target), tool="t", event="preview")
    assert target.exists()


def test_secret_not_in_repr():
    s = make(shopify_client_secret="shpss_supersecret")
    assert "supersecret" not in repr(s)
    assert "supersecret" not in str(s.model_dump())


def test_missing_settings_listed():
    assert make().missing_shopify_settings() == [
        "SHOPIFY_STORE",
        "SHOPIFY_CLIENT_ID",
        "SHOPIFY_CLIENT_SECRET",
    ]
