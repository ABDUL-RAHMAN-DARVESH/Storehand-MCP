"""The shared MCPServer instance and process-wide state.

Tool modules import `mcp` and register themselves with decorators.
`state.client` is created lazily so the server can start (and list tools)
even before Shopify is configured; tests replace it with a mocked client.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from storehand_mcp import __version__
from storehand_mcp.config import Settings, get_settings
from storehand_mcp.safety import ConfirmTokens, SafetyError
from storehand_mcp.shopify import ShopifyClient, ShopifyError

# httpx logs every request URL at INFO; keep stderr quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)

INSTRUCTIONS = """\
Tools for a Shopify store owner: find orders, look up an order, check stock,
search products, change a price and issue refunds.

- Search first, then act: use search_orders / search_products to find IDs.
- Results are paginated: pass next_cursor as cursor to get more.
- Write tools (update_product_price, create_refund) work in two steps: the
  first call returns a preview and a confirm_token. Show the preview to the
  user and only call again with confirm_token after the user clearly agrees.
- Money amounts are in the shop's currency.
"""

mcp = MCPServer(
    "storehand",
    title="Storehand for Shopify",
    instructions=INSTRUCTIONS,
    version=__version__,
)


@dataclass
class State:
    settings: Settings | None = None
    client: ShopifyClient | None = None
    tokens: ConfirmTokens | None = None

    def get_settings(self) -> Settings:
        if self.settings is None:
            self.settings = get_settings()
        return self.settings

    def get_tokens(self) -> ConfirmTokens:
        if self.tokens is None:
            self.tokens = ConfirmTokens(self.get_settings().confirm_token_ttl_seconds)
        return self.tokens

    def get_client(self) -> ShopifyClient:
        if self.client is None:
            self.client = ShopifyClient(self.get_settings())
        return self.client


state = State()


@contextmanager
def tool_errors() -> Iterator[None]:
    """Turn ShopifyError / SafetyError into ToolError so the model sees a helpful message."""
    try:
        yield
    except ShopifyError as exc:
        raise ToolError(exc.message) from None
    except SafetyError as exc:
        raise ToolError(str(exc)) from None
