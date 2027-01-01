"""Fetch live positions for master + copies and compare them.

Used by the Positions page and by the 2s reconciliation loop, so both always
agree on what "expected" means.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ..brokers import get_client
from ..brokers.base import BrokerError, Position
from ..instruments import lot_size_for, round_to_lot
from ..models import AccountRole, BrokerAccount
from .order_fields import copy_product


@dataclass
class AccountPositions:
    account: BrokerAccount
    positions: dict[tuple[str, str, str], Position] = field(default_factory=dict)
    error: str = ""
    error_code: str = ""


def master_account() -> BrokerAccount | None:
    return BrokerAccount.objects.filter(role=AccountRole.MASTER, active=True).first()


def fetch(account: BrokerAccount) -> AccountPositions:
    result = AccountPositions(account)
    if not account.access_token:
        result.error = "Not logged in to Zerodha."
        result.error_code = "token"
        return result
    try:
        # Keyed by product too: the same symbol can be held as MIS and NRML.
        for p in get_client(account).positions():
            result.positions[(p.exchange, p.tradingsymbol, p.product)] = p
    except BrokerError as exc:
        result.error = str(exc)
        result.error_code = exc.code
    return result


def _totals(positions) -> dict[tuple[str, str, str], dict]:
    """Quantity and P&L per instrument and product, with the master's special
    products counted as the product their copies use."""
    totals: dict[tuple[str, str, str], dict] = {}
    for p in positions:
        product = copy_product(p.product) if p.product else ""
        row = totals.setdefault((p.exchange, p.tradingsymbol, product), {"qty": 0, "pnl": None})
        row["qty"] += p.net_quantity
        if p.pnl is not None:
            row["pnl"] = (row["pnl"] or Decimal(0)) + p.pnl
    return totals


def compare(master: AccountPositions, copy: AccountPositions) -> list[dict]:
    """One row per instrument + product held by either side, net quantities only.

    A difference of less than one lot is fine: it is a leftover of a multiplier
    like 0.5 that can't be traded yet (see CopyPlan).
    """
    multiplier = copy.account.multiplier
    masters, copies = _totals(master.positions.values()), _totals(copy.positions.values())
    rows = []
    for key in sorted(set(masters) | set(copies)):
        exchange, symbol, product = key
        master_qty = masters[key]["qty"] if key in masters else 0
        actual = copies[key]["qty"] if key in copies else 0
        lot = lot_size_for(symbol, exchange)
        exact = Decimal(master_qty) * multiplier
        rows.append({
            "exchange": exchange,
            "symbol": symbol,
            "product": product,
            "lot": lot,
            "master_qty": master_qty,
            "expected": round_to_lot(exact, lot),
            "actual": actual,
            "pnl": copies[key]["pnl"] if key in copies else None,
            "ok": abs(exact - actual) < lot,
        })
    return rows
