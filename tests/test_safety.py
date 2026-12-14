from __future__ import annotations

import json
from decimal import Decimal

import pytest

from storehand_mcp import audit
from storehand_mcp.safety import (
    ConfirmTokens,
    SafetyError,
    check_price_change,
    check_refund_limit,
)

ARGS = {"order_id": "gid://shopify/Order/1", "amount": "100.00"}


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def test_token_round_trip():
    tokens = ConfirmTokens(300)
    token, tid = tokens.issue("create_refund", ARGS)
    assert token.startswith(tid + ".")
    assert tokens.verify_and_consume("create_refund", token, dict(ARGS)).token_id == tid


def test_token_works_once():
    tokens = ConfirmTokens(300)
    token, _ = tokens.issue("create_refund", ARGS)
    tokens.verify_and_consume("create_refund", token, ARGS)
    with pytest.raises(SafetyError, match="already used"):
        tokens.verify_and_consume("create_refund", token, ARGS)


def test_token_bound_to_arguments():
    tokens = ConfirmTokens(300)
    token, _ = tokens.issue("create_refund", ARGS)
    with pytest.raises(SafetyError, match="does not match"):
        tokens.verify_and_consume("create_refund", token, {**ARGS, "amount": "4999.00"})


def test_token_bound_to_tool():
    tokens = ConfirmTokens(300)
    token, _ = tokens.issue("update_product_price", ARGS)
    with pytest.raises(SafetyError, match="does not match"):
        tokens.verify_and_consume("create_refund", token, ARGS)


def test_token_expires():
    clock = Clock()
    tokens = ConfirmTokens(300, clock=clock)
    token, _ = tokens.issue("create_refund", ARGS)
    clock.t += 301
    with pytest.raises(SafetyError, match="expired"):
        tokens.verify_and_consume("create_refund", token, ARGS)


def test_token_from_other_server_session_rejected():
    token, _ = ConfirmTokens(300).issue("create_refund", ARGS)
    with pytest.raises(SafetyError, match="does not match"):
        ConfirmTokens(300).verify_and_consume("create_refund", token, ARGS)


@pytest.mark.parametrize("bad", ["", "abc", "a.b.c", "x.y", "1.notanumber.sig"])
def test_malformed_or_forged_tokens(bad):
    tokens = ConfirmTokens(300)
    with pytest.raises(SafetyError):
        tokens.verify_and_consume("create_refund", bad, ARGS)


def test_tampered_expiry_rejected():
    clock = Clock()
    tokens = ConfirmTokens(300, clock=clock)
    token, _ = tokens.issue("create_refund", ARGS)
    tid, exp, sig = token.split(".")
    clock.t += 301
    with pytest.raises(SafetyError, match="does not match"):
        tokens.verify_and_consume("create_refund", f"{tid}.{int(exp) + 9999}.{sig}", ARGS)


@pytest.mark.parametrize(
    ("old", "new", "pct"),
    [("100", "120", "20.0"), ("799.00", "749.00", "6.3"), ("100", "150", "50.0")],
)
def test_price_change_allowed(old, new, pct):
    assert check_price_change(Decimal(old), Decimal(new), Decimal("50")) == Decimal(pct)


@pytest.mark.parametrize(
    ("old", "new", "match"),
    [
        ("100", "151", "above this server's limit"),
        ("100", "0", "greater than 0"),
        ("100", "-5", "greater than 0"),
        ("100", "100.00", "already"),
        ("100", "99.999", "2 decimal places"),
        ("0", "10", "current price is 0"),
    ],
)
def test_price_change_refused(old, new, match):
    with pytest.raises(SafetyError, match=match):
        check_price_change(Decimal(old), Decimal(new), Decimal("50"))


def test_refund_limit():
    check_refund_limit(Decimal("5000"), Decimal("5000"), "INR")  # equal is allowed
    with pytest.raises(SafetyError, match="manual approval"):
        check_refund_limit(Decimal("5000.01"), Decimal("5000"), "INR")


def test_audit_log_scrubs_sensitive_keys(tmp_path):
    path = tmp_path / "audit.jsonl"
    audit.record(
        str(path),
        tool="create_refund",
        event="preview",
        order="#1001",
        email="priya@example.com",
        nested={"customer": "Priya", "amount": "1.00", "access_token": "shpat_x"},
    )
    entry = json.loads(path.read_text(encoding="utf-8"))
    text = path.read_text(encoding="utf-8")
    assert entry["tool"] == "create_refund" and entry["order"] == "#1001"
    assert "priya" not in text.lower() and "shpat" not in text
    assert entry["nested"] == {"amount": "1.00"}
