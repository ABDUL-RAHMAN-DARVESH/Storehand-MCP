from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest

from storehand_mcp.config import Settings
from storehand_mcp.shopify.client import MAX_ATTEMPTS, ShopifyClient, ShopifyError
from tests.conftest import (
    ACCESS_TOKEN,
    GRAPHQL_URL,
    SECRET,
    TOKEN_URL,
    gql_ok,
    token_response,
)

SHOP = {"shop": {"name": "Test", "currencyCode": "INR", "myshopifyDomain": "test-store"}}


async def test_token_request_shape_and_header(client, mock_shopify):
    tok = mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    gql = mock_shopify.post(GRAPHQL_URL).mock(return_value=gql_ok(SHOP))

    data = await client.graphql("query { shop { name } }")

    assert data == SHOP
    form = parse_qs(tok.calls[0].request.content.decode())
    assert form == {
        "grant_type": ["client_credentials"],
        "client_id": ["client-id-123"],
        "client_secret": [SECRET],
    }
    assert tok.calls[0].request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert gql.calls[0].request.headers["X-Shopify-Access-Token"] == ACCESS_TOKEN
    assert json.loads(gql.calls[0].request.content)["query"] == "query { shop { name } }"
    assert "read_orders" in client.granted_scopes


async def test_token_cached_then_refreshed_before_expiry(client, mock_shopify, clock):
    tok = mock_shopify.post(TOKEN_URL).mock(
        side_effect=[token_response("t1"), token_response("t2")]
    )
    gql = mock_shopify.post(GRAPHQL_URL).mock(return_value=gql_ok(SHOP))

    await client.graphql("q")
    await client.graphql("q")
    assert tok.call_count == 1

    clock.now += 86399 - 299  # inside the 5-minute refresh margin
    await client.graphql("q")
    assert tok.call_count == 2
    assert gql.calls[-1].request.headers["X-Shopify-Access-Token"] == "t2"


async def test_401_refreshes_token_once(client, mock_shopify):
    tok = mock_shopify.post(TOKEN_URL).mock(
        side_effect=[token_response("old"), token_response("new")]
    )
    mock_shopify.post(GRAPHQL_URL).mock(
        side_effect=[httpx.Response(401, json={"errors": "Unauthorized"}), gql_ok(SHOP)]
    )
    assert await client.graphql("q") == SHOP
    assert tok.call_count == 2


async def test_throttled_waits_using_cost_then_succeeds(client, mock_shopify, sleeper):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    throttled = httpx.Response(
        200,
        json={
            "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
            "extensions": {
                "cost": {
                    "requestedQueryCost": 300,
                    "actualQueryCost": None,
                    "throttleStatus": {
                        "maximumAvailable": 2000,
                        "currentlyAvailable": 100,
                        "restoreRate": 100,
                    },
                }
            },
        },
    )
    mock_shopify.post(GRAPHQL_URL).mock(side_effect=[throttled, gql_ok(SHOP)])

    assert await client.graphql("q") == SHOP
    # needs 200 more points at 100/s -> about 2 s
    assert any(1.9 < s < 2.5 for s in sleeper.calls)


async def test_throttled_every_time_gives_up(client, mock_shopify):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    throttled = httpx.Response(
        200, json={"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}
    )
    gql = mock_shopify.post(GRAPHQL_URL).mock(return_value=throttled)
    with pytest.raises(ShopifyError) as e:
        await client.graphql("q")
    assert e.value.code == "THROTTLED"
    assert gql.call_count == MAX_ATTEMPTS


@pytest.mark.parametrize("status", [429, 500, 502, 503])
async def test_retryable_http_statuses(client, mock_shopify, status):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    mock_shopify.post(GRAPHQL_URL).mock(
        side_effect=[httpx.Response(status, headers={"Retry-After": "1"}), gql_ok(SHOP)]
    )
    assert await client.graphql("q") == SHOP


async def test_network_error_retried(client, mock_shopify):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    mock_shopify.post(GRAPHQL_URL).mock(side_effect=[httpx.ConnectError("boom"), gql_ok(SHOP)])
    assert await client.graphql("q") == SHOP


async def test_internal_server_error_in_body_retried(client, mock_shopify):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    ise = httpx.Response(
        200,
        json={"errors": [{"message": "x", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}]},
    )
    mock_shopify.post(GRAPHQL_URL).mock(side_effect=[ise, gql_ok(SHOP)])
    assert await client.graphql("q") == SHOP


async def test_access_denied_explains_scopes(client, mock_shopify):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    denied = httpx.Response(
        200,
        json={
            "data": None,
            "errors": [{"message": "Access denied.", "extensions": {"code": "ACCESS_DENIED"}}],
        },
    )
    gql = mock_shopify.post(GRAPHQL_URL).mock(return_value=denied)
    with pytest.raises(ShopifyError) as e:
        await client.graphql("q")
    assert e.value.code == "ACCESS_DENIED"
    assert "scope" in e.value.message
    assert gql.call_count == 1  # not retried


async def test_execute_returns_partial_data(client, mock_shopify):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    partial = httpx.Response(
        200,
        json={
            "data": {"order": {"name": "#1001", "customer": None}},
            "errors": [{"message": "denied", "extensions": {"code": "ACCESS_DENIED"}}],
        },
    )
    mock_shopify.post(GRAPHQL_URL).mock(return_value=partial)
    result = await client.execute("q")
    assert result.data["order"]["name"] == "#1001"
    assert result.error_codes() == {"ACCESS_DENIED"}


async def test_low_bucket_waits_before_next_request(client, mock_shopify, sleeper):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    mock_shopify.post(GRAPHQL_URL).mock(side_effect=[gql_ok(SHOP, available=50), gql_ok(SHOP)])
    await client.graphql("q")
    assert sleeper.calls == []
    await client.graphql("q")
    # floor is 200 (10% of 2000); 150 points short at 100/s -> 1.5 s
    assert sleeper.calls == [pytest.approx(1.5)]


@pytest.mark.parametrize(
    ("body", "hint"),
    [
        ({"error": "app_not_installed"}, "Install the app"),
        ({"error": "shop_not_permitted"}, "same Dev Dashboard organization"),
        ({"error": "invalid_client"}, "SHOPIFY_CLIENT_SECRET"),
    ],
)
async def test_token_errors_are_helpful_and_secret_free(client, mock_shopify, body, hint):
    mock_shopify.post(TOKEN_URL).mock(return_value=httpx.Response(400, json=body))
    with pytest.raises(ShopifyError) as e:
        await client.graphql("q")
    assert e.value.code == "AUTH_FAILED"
    assert hint in e.value.message
    assert SECRET not in e.value.message


async def test_secrets_never_in_any_error(client, mock_shopify):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    mock_shopify.post(GRAPHQL_URL).mock(side_effect=httpx.ConnectError(f"fail {ACCESS_TOKEN}"))
    with pytest.raises(ShopifyError) as e:
        await client.graphql("q")
    assert ACCESS_TOKEN not in str(e.value)
    assert SECRET not in str(e.value)


@pytest.mark.parametrize("status", [402, 404, 423])
async def test_non_retryable_http_errors(client, mock_shopify, status):
    mock_shopify.post(TOKEN_URL).mock(return_value=token_response())
    gql = mock_shopify.post(GRAPHQL_URL).mock(return_value=httpx.Response(status))
    with pytest.raises(ShopifyError):
        await client.graphql("q")
    assert gql.call_count == 1


async def test_write_scope_implies_read(client, mock_shopify):
    mock_shopify.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "t",
                "scope": "read_inventory,write_orders,write_products",
                "expires_in": 86399,
            },
        )
    )
    mock_shopify.post(GRAPHQL_URL).mock(return_value=gql_ok(SHOP))
    await client.graphql("q")
    assert {"read_orders", "read_products", "write_orders"} <= client.granted_scopes


def test_missing_config_message():
    with pytest.raises(ShopifyError) as e:
        ShopifyClient(Settings(_env_file=None))
    assert "SHOPIFY_STORE" in e.value.message
    assert e.value.code == "NOT_CONFIGURED"
