"""Lot-size / tick-size lookup and rounding helpers."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from .market import FNO_EXCHANGES
from .models import Instrument


def known_lot_size(tradingsymbol: str, exchange: str) -> int | None:
    """Lot size, or None if it's an F&O contract that hasn't been synced.
    Shares trade in single units, so they never need a sync."""
    row = (
        Instrument.objects.filter(exchange=exchange, tradingsymbol=tradingsymbol)
        .values_list("lot_size", flat=True)
        .first()
    )
    if row:
        return int(row)
    return None if exchange in FNO_EXCHANGES else 1


def lot_size_for(tradingsymbol: str, exchange: str, default: int = 1) -> int:
    """Lot size for an instrument, or `default` if it isn't synced."""
    return known_lot_size(tradingsymbol, exchange) or default


def round_to_lot(quantity, lot_size: int) -> int:
    """Round a quantity toward zero to a whole number of lots.

    Uses exact decimal arithmetic: with floats, 650 x 0.7 is 454.99999999999994
    and would lose a lot. May return 0 (the caller decides what to do).
    """
    quantity, lot = Decimal(str(quantity)), max(int(lot_size), 1)
    signed = int(abs(quantity) // lot) * lot
    return -signed if quantity < 0 else signed


def tick_price(tradingsymbol: str, exchange: str, price: Decimal, side: str) -> Decimal | None:
    """`price` moved to a valid price step, in the direction that fills more
    easily (BUY up, SELL down). None if the step isn't known."""
    tick = (
        Instrument.objects.filter(exchange=exchange, tradingsymbol=tradingsymbol)
        .values_list("tick_size", flat=True)
        .first()
    )
    if not tick:
        return None
    rounding = ROUND_CEILING if side == "BUY" else ROUND_FLOOR
    return (Decimal(price) / tick).to_integral_value(rounding=rounding) * tick
