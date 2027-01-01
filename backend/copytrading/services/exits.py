"""Never let a copied exit open a position.

When the master closes a position the copy doesn't (fully) hold - its entry was
refused, it was opened before the app started, or you closed it by hand - copying
the exit as is would open the opposite position, e.g. sell an option short.

1. When a master order is first seen, MasterPosition works out what the master
   held just before it (Trade.position_before).
2. Right before a copy order is placed, exit_limit() says how much of it may be
   traded. Orders that open a position are not limited.

Quantities are signed: + long, - short.
"""

from __future__ import annotations

import time
from decimal import Decimal

from ..brokers import get_client
from ..instruments import lot_size_for, round_to_lot
from ..market import to_ist
from ..models import BrokerAccount, CopyOrder, CopyOrderStatus, CopyPlan, Side, Trade
from .order_fields import copy_product, has_tag, order_tag

# Zerodha's positions can trail its order list by a moment: look again a few
# times before trusting a surprising answer.
LOOKS = 4
LOOK_DELAY = 0.3


def _sign(side: str) -> int:
    return 1 if str(side).upper() == Side.BUY else -1


def _net(positions, key: tuple) -> int:
    exchange, symbol, product = key
    return sum(
        p.net_quantity for p in positions
        if (p.exchange, p.tradingsymbol, copy_product(p.product)) == (exchange, symbol, product)
    )


class MasterPosition:
    """What the master held just before one of today's orders."""

    def __init__(self, master: BrokerAccount):
        self.client = get_client(master)

    def before(self, order: dict, *, is_open: bool) -> int:
        """Raises BrokerError if Zerodha doesn't answer."""
        exchange, symbol = order.get("exchange"), order.get("tradingsymbol")
        product = copy_product(order.get("product") or "")
        for look in range(LOOKS):
            if look:
                time.sleep(LOOK_DELAY)
            positions = [p for p in self.client.positions()
                         if (p.exchange, p.tradingsymbol) == (exchange, symbol)]
            orders = [o for o in self.client.orders()
                      if (o.get("exchange"), o.get("tradingsymbol")) == (exchange, symbol)]
            # Over all products together, positions must add up to yesterday's
            # quantity plus today's fills. If not, one list is newer than the other.
            agree = sum(p.net_quantity for p in positions) == (
                sum(p.overnight_quantity for p in positions) + sum(map(self._filled, orders))
            )
            if agree:
                break

        orders = [o for o in orders if copy_product(o.get("product") or "") == product]
        when = self._time(order)
        if agree:
            # Counting back from now also handles positions converted MIS <-> NRML.
            net = _net(positions, (exchange, symbol, product))
            if is_open:  # everything but its own fills so far happened before it
                return net - self._filled(order)
            return net - sum(self._filled(o) for o in orders if self._time(o) >= when)
        # Positions are out of date: count forward from yesterday instead.
        overnight = sum(p.overnight_quantity for p in positions
                        if copy_product(p.product) == product)
        return overnight + sum(
            self._filled(o) for o in orders
            if o.get("order_id") != order.get("order_id") and (is_open or self._time(o) < when)
        )

    @staticmethod
    def _filled(o: dict) -> int:
        return _sign(o.get("transaction_type")) * int(o.get("filled_quantity") or 0)

    @staticmethod
    def _time(o: dict) -> tuple:
        stamp = to_ist(o.get("exchange_update_timestamp")) or to_ist(o.get("order_timestamp"))
        return (stamp.timestamp() if stamp else 0, str(o.get("order_id")))


def closes_position(trade: Trade) -> bool:
    """Did this master order close (part of) a position?"""
    return bool(trade.position_before) and trade.position_before * _sign(trade.side) < 0


def exit_limit(trade: Trade, account: BrokerAccount, wanted: int, *, grown=False) -> int:
    """How much of `wanted` may be traded on `account` for this master order.

    grown=True: the master enlarged an exit order that is still open; the extra
    is an exit too. Raises BrokerError if Zerodha doesn't answer.
    """
    if not closes_position(trade):
        return wanted
    master_qty = trade.filled_quantity if trade.is_terminal else trade.quantity
    opening = 0 if grown else max(master_qty - abs(trade.position_before), 0)
    # An order that reverses the position may still open its part of the new one.
    extra = round_to_lot(Decimal(opening) * account.multiplier,
                         lot_size_for(trade.tradingsymbol, trade.exchange))
    limit = 0
    for look in range(LOOKS):
        if look:
            time.sleep(LOOK_DELAY)
        held = -_sign(trade.side) * _expected_position(trade, account)
        limit = max(held + extra, 0)
        if limit >= wanted:
            return wanted
    return limit


def _expected_position(trade: Trade, account: BrokerAccount) -> int:
    """What the account holds, counting copies of other orders still being filled."""
    key = (trade.exchange, trade.tradingsymbol, copy_product(trade.product))
    others = [
        t for t in Trade.objects.filter(
            account_id=trade.account_id, finalized=False, filled_quantity__gt=0,
            exchange=trade.exchange, tradingsymbol=trade.tradingsymbol,
        ).exclude(pk=trade.pk)
        if copy_product(t.product) == key[2]
        # Of several exits at once, the earlier ones go first.
        and (t.side != trade.side or t.pk < trade.pk)
    ]
    client = get_client(account)
    # The order book is read before and after the positions, so an order filling
    # in between can only make us allow a normal exit, never block one.
    book_before = client.orders() if others else []
    net = _net(client.positions(), key)
    book_after = client.orders() if others else []
    for t in others:
        book = book_after if t.side == trade.side else book_before
        net += _sign(t.side) * _still_to_fill(t, account, book)
    return net


def _still_to_fill(trade: Trade, account: BrokerAccount, book: list[dict]) -> int:
    copies = list(CopyOrder.objects.filter(trade=trade, account=account, is_dry_run=False))
    if not copies:
        return 0
    filled = 0
    for co in copies:
        o = next((o for o in book if has_tag(o, order_tag(co))), {})
        if (
            co.status in (CopyOrderStatus.FAILED, CopyOrderStatus.SKIPPED)
            or "REJECTED" in (co.broker_status, o.get("status"))
        ):
            return 0  # it won't be filled any more
        filled += int(o.get("filled_quantity") or 0)
    target = Decimal(trade.filled_quantity) * account.multiplier
    plan = CopyPlan.objects.filter(trade=trade, account=account).first()
    if plan:
        target -= _sign(trade.side) * plan.carry
        if plan.cap is not None:
            target = min(target, plan.cap)
    return max(int(target) - filled, 0)
