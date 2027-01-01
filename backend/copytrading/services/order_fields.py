"""How this app's orders look at Zerodha: tag, variety and product."""

from __future__ import annotations

# Copies are always plain orders: a copied "amo", "iceberg" or "co" order needs
# extra fields and is refused during market hours.
VARIETY = "regular"
# Starts the tag of every order this app places (Zerodha allows 20 characters).
TAG_PREFIX = "copytrade"
_PRODUCTS = ("MIS", "NRML", "CNC", "MTF")


def copy_product(product: str) -> str:
    """Cover / bracket products are intraday; plain orders use MIS for that."""
    if not product:
        return "NRML"
    return product if product in _PRODUCTS else "MIS"


def order_tag(copy_order) -> str:
    return f"{TAG_PREFIX}{copy_order.id}"


def has_tag(o: dict, tag: str) -> bool:
    return tag in (o.get("tags") or []) or o.get("tag") == tag


def is_our_order(o: dict) -> bool:
    """Was this broker order placed by this app?"""
    tags = o.get("tags") or [o.get("tag")]
    return any(str(t or "").startswith(TAG_PREFIX) for t in tags)
