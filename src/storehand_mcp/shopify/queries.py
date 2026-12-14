"""Every GraphQL query and mutation used by storehand-mcp, in one place.

Names were checked against the GraphQL Admin API reference for 2026-10, and
`scripts/validate_queries.py` validates every string here against the live
schema of your store.
"""

SHOP_INFO = """
query ShopInfo {
  shop {
    name
    currencyCode
    myshopifyDomain
  }
}
"""

_MONEY = "shopMoney { amount currencyCode }"

ORDER_SUMMARY_FIELDS = f"""
fragment OrderSummary on Order {{
  id
  name
  createdAt
  processedAt
  displayFinancialStatus
  displayFulfillmentStatus
  currentTotalPriceSet {{ {_MONEY} }}
  tags
  cancelledAt
}}
"""

SEARCH_ORDERS = (
    """
query SearchOrders($first: Int!, $after: String, $query: String,
                   $sortKey: OrderSortKeys, $reverse: Boolean) {
  orders(first: $first, after: $after, query: $query, sortKey: $sortKey, reverse: $reverse) {
    pageInfo { hasNextPage endCursor }
    nodes { ...OrderSummary }
  }
}
"""
    + ORDER_SUMMARY_FIELDS
)

# Customer fields are protected customer data. They are fetched in separate
# queries so a denied field never hides the rest of the order.
ORDER_CUSTOMERS = """
query OrderCustomers($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Order { id customer { displayName } }
  }
}
"""

ORDER_DETAIL_FIELDS = f"""
fragment OrderDetail on Order {{
  id
  name
  createdAt
  processedAt
  cancelledAt
  closed
  displayFinancialStatus
  displayFulfillmentStatus
  note
  tags
  refundable
  currentTotalPriceSet {{ {_MONEY} }}
  totalRefundedSet {{ {_MONEY} }}
  lineItems(first: 50) {{
    nodes {{
      id
      name
      sku
      quantity
      refundableQuantity
      originalUnitPriceSet {{ {_MONEY} }}
    }}
  }}
}}
"""

GET_ORDER_BY_ID = (
    """
query GetOrder($id: ID!) {
  order(id: $id) { ...OrderDetail }
}
"""
    + ORDER_DETAIL_FIELDS
)

GET_ORDER_BY_NAME = (
    """
query GetOrderByName($query: String!) {
  orders(first: 1, query: $query) {
    nodes { ...OrderDetail }
  }
}
"""
    + ORDER_DETAIL_FIELDS
)

ORDER_CUSTOMER_DETAIL = """
query OrderCustomerDetail($id: ID!) {
  order(id: $id) {
    customer { displayName email }
  }
}
"""

SEARCH_PRODUCTS = """
query SearchProducts($first: Int!, $after: String, $query: String,
                     $sortKey: ProductSortKeys, $reverse: Boolean) {
  products(first: $first, after: $after, query: $query, sortKey: $sortKey, reverse: $reverse) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      title
      status
      vendor
      productType
      totalInventory
      tracksInventory
      variants(first: 10) {
        nodes { id title sku price inventoryQuantity }
      }
    }
  }
}
"""

CHECK_INVENTORY = """
query CheckInventory($first: Int!, $after: String, $query: String) {
  productVariants(first: $first, after: $after, query: $query) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      title
      displayName
      sku
      price
      inventoryQuantity
      product { id title status }
      inventoryItem { tracked }
    }
  }
}
"""

# ------------------------------------------------------------------- resources

SHOP_POLICIES = """
query ShopPolicies {
  shop {
    shopPolicies { type title body url updatedAt }
  }
}
"""

# ----------------------------------------------------------------- write tools

GET_VARIANT = """
query GetVariant($id: ID!) {
  productVariant(id: $id) {
    id
    displayName
    sku
    price
    product { id title }
  }
}
"""

UPDATE_VARIANT_PRICE = """
mutation UpdateVariantPrice($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
    productVariants { id price }
    userErrors { field message }
  }
}
"""

SUGGEST_REFUND = f"""
query SuggestRefund($id: ID!, $items: [RefundLineItemInput!], $shipping: Boolean) {{
  order(id: $id) {{
    id
    name
    refundable
    suggestedRefund(refundLineItems: $items, refundShipping: $shipping) {{
      amountSet {{ {_MONEY} }}
      maximumRefundableSet {{ {_MONEY} }}
      suggestedTransactions {{
        amountSet {{ {_MONEY} }}
        gateway
        kind
        parentTransaction {{ id }}
      }}
    }}
  }}
}}
"""

# @idempotent is required on refundCreate since API 2026-04.
REFUND_CREATE = f"""
mutation CreateRefund($input: RefundInput!, $key: String!) {{
  refundCreate(input: $input) @idempotent(key: $key) {{
    refund {{ id totalRefundedSet {{ {_MONEY} }} }}
    order {{ id name displayFinancialStatus }}
    userErrors {{ field message }}
  }}
}}
"""

# ---------------------------------------------------------------- seeding only

PRIMARY_LOCATION = """
query PrimaryLocation {
  location { id }
}
"""

PRODUCT_SET = """
mutation SeedProduct($input: ProductSetInput!, $identifier: ProductSetIdentifiers) {
  productSet(synchronous: true, input: $input, identifier: $identifier) {
    product { id title variants(first: 10) { nodes { id sku price } } }
    userErrors { field message }
  }
}
"""

ORDER_CREATE = """
mutation SeedOrder($order: OrderCreateOrderInput!, $options: OrderCreateOptionsInput) {
  orderCreate(order: $order, options: $options) {
    order { id name }
    userErrors { field message }
  }
}
"""

ORDER_DELETE = """
mutation DeleteSeedOrder($id: ID!) {
  orderDelete(orderId: $id) {
    deletedId
    userErrors { field message }
  }
}
"""

ALL_OPERATIONS = {
    name: value
    for name, value in dict(globals()).items()
    if name.isupper()
    and isinstance(value, str)
    and not name.startswith("_")
    and not name.endswith("_FIELDS")
}
