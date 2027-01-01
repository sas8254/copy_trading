"""Create and place copy orders.

What gets placed depends on the trade's copy style and the order kind:

- mirror, main copy: same order type / limit / trigger as the master's order,
  placed while it is still open.
- on_fill, main copy: placed once the master has filled. LIMIT is copied at the
  master's average fill price; MARKET / SL / SL-M become MARKET (the master's
  stop has already triggered).
- top-up: MARKET order for whatever the main copy didn't fill (see sync.py).

The global copy mode (off / dry_run / live) is re-checked right before placing,
so switching it takes effect immediately. Idempotent: one CopyOrder per
(trade, copy account, kind), and every order carries its own tag, so after a
timeout or crash we look for it in the order book instead of sending it again.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError
from django.db.models import Sum
from django.utils import timezone

from ..brokers import get_client
from ..brokers.base import BrokerError, OrderRequest
from ..instruments import known_lot_size, round_to_lot, tick_price
from ..locks import PLACE_ORDER, try_lock
from ..market import is_market_open, last_token_reset
from ..models import (
    AccountRole,
    AlertKind,
    AppSettings,
    BrokerAccount,
    CopyMode,
    CopyOrder,
    CopyOrderKind,
    CopyOrderStatus,
    CopyPlan,
    CopyStyle,
    ErrorKind,
    Side,
    Trade,
    ZeroQtyPolicy,
)
from .alerts import broadcast, raise_alert
from .exits import exit_limit
from .order_fields import VARIETY, copy_product, has_tag, order_tag

logger = logging.getLogger(__name__)


def copy_accounts():
    return BrokerAccount.objects.filter(role=AccountRole.COPY, active=True)


def copy_quantity(
    trade: Trade, account: BrokerAccount, master_qty: int, *, alert=True, mode=None,
) -> int:
    """How much `account` should copy when the master trades `master_qty`.

    master_qty x multiplier, plus what earlier orders left over, rounded down to
    whole lots. The new leftover is saved (see CopyPlan). Returns 0 to skip.
    """
    plan = CopyPlan.objects.filter(trade=trade, account=account).first()
    qty = _whole_lots(trade, account, master_qty, plan, alert=alert, mode=mode)
    return qty if plan is None or plan.cap is None else min(qty, plan.cap)


def _whole_lots(trade, account, master_qty: int, plan: CopyPlan | None, *, alert, mode) -> int:
    multiplier = account.multiplier
    lot = known_lot_size(trade.tradingsymbol, trade.exchange)
    if lot is None:
        if multiplier == multiplier.to_integral_value():
            # A whole multiple of the master's quantity is always whole lots.
            return max(master_qty, 0) * int(multiplier)
        if alert and master_qty > 0:
            raise_alert(
                AlertKind.ORDER_FAILED,
                f"{trade.tradingsymbol} was not copied to '{account.label}': its lot size "
                f"isn't known yet. Log in the master again to sync lot sizes.",
                account=account,
                dedup_key=f"nolot:{account.id}:{trade.tradingsymbol}",
            )
        return 0

    dry = (mode or AppSettings.load().mode) != CopyMode.LIVE
    if plan is None:
        plan = CopyPlan(trade=trade, account=account, is_dry_run=dry,
                        carry_in=_carry(trade, account, dry))
    sign = 1 if trade.side == Side.BUY else -1
    # Everything below is in the direction of the order: + means "trade this much".
    wanted = Decimal(max(master_qty, 0)) * multiplier
    along = wanted + sign * plan.carry_in if wanted else Decimal(0)
    qty = max(round_to_lot(along, lot), 0)
    if not qty and along > 0 and account.zero_qty_policy == ZeroQtyPolicy.ROUND_UP:
        qty = lot

    carry = sign * (wanted - qty)
    if plan.pk is None or plan.carry != carry:
        plan.carry = carry
        plan.save()

    if not qty and along > 0 and alert and account.zero_qty_policy == ZeroQtyPolicy.SKIP_ALERT:
        raise_alert(
            AlertKind.ZERO_QTY,
            f"Copy qty rounded to 0 for {trade.tradingsymbol} on '{account.label}' "
            f"(master {master_qty} x{multiplier}, lot {lot}). Skipped for now; it is "
            f"added to the next {trade.tradingsymbol} order.",
            account=account,
            dedup_key=f"zeroqty:{account.id}:{trade.tradingsymbol}",
        )
    return qty


def _carry(trade: Trade, account: BrokerAccount, dry: bool) -> Decimal:
    """Leftover from this account's earlier copies of the same instrument."""
    plans = CopyPlan.objects.filter(
        account=account, is_dry_run=dry, trade__account_id=trade.account_id,
        trade__exchange=trade.exchange, trade__tradingsymbol=trade.tradingsymbol,
        trade__product=trade.product,
    ).exclude(trade=trade)
    if trade.product == "MIS":  # intraday positions never survive the day
        plans = plans.filter(trade__observed_at__gte=last_token_reset())
    return plans.aggregate(total=Sum("carry"))["total"] or Decimal(0)


def create_copy_order(
    trade: Trade, account: BrokerAccount, qty: int, *, kind=CopyOrderKind.COPY, mode=None,
) -> CopyOrder | None:
    """Record a copy order and queue it for placement. Returns None if one of
    this kind already exists for (trade, account)."""
    mode = mode or AppSettings.load().mode
    defaults = {"computed_quantity": qty, "is_dry_run": mode != CopyMode.LIVE}
    if qty <= 0:
        defaults.update(status=CopyOrderStatus.SKIPPED,
                        error_message="Quantity rounded to 0 lots.")
    try:
        co, created = CopyOrder.objects.get_or_create(
            trade=trade, account=account, kind=kind, defaults=defaults
        )
    except IntegrityError:
        return None
    if not created:
        return None
    if co.status == CopyOrderStatus.PENDING:
        from ..tasks import place_copy_order

        place_copy_order.delay(co.id)
    return co


def dispatch_trade(trade: Trade, master_qty: int) -> int:
    """Create the main copy order on every enabled copy account. Returns the
    number of copies queued."""
    mode = AppSettings.load().mode
    if mode == CopyMode.OFF:
        return 0
    queued = 0
    for account in copy_accounts():
        qty = copy_quantity(trade, account, master_qty, mode=mode)
        if create_copy_order(trade, account, qty, mode=mode) and qty:
            queued += 1
    return queued


def requeue_stuck_orders() -> int:
    """Queue copy orders again that are still waiting to be placed long after
    they should have been (worker crashed, task lost)."""
    from ..tasks import place_copy_order

    cutoff = timezone.now() - timedelta(seconds=settings.COPYTRADING_REQUEUE_SECONDS)
    stuck = list(CopyOrder.objects.filter(
        status=CopyOrderStatus.PENDING, trade__finalized=False, updated_at__lt=cutoff
    ))
    for co in stuck:
        co.save(update_fields=["updated_at"])  # not again on the next pass
        logger.warning("copy order %s is still pending; queueing it again", co.id)
        place_copy_order.delay(co.id)
    return len(stuck)


def _price(value) -> float | None:
    return float(value) if value is not None else None


def _fill_price(trade: Trade) -> Decimal | None:
    """The master's average fill price as a valid order price. An average like
    100.03 is refused when prices move in steps of 0.05, so round it to a step;
    if the step isn't known, use the master's own limit price."""
    if not trade.average_price:
        return trade.price
    exact = tick_price(trade.tradingsymbol, trade.exchange, trade.average_price, trade.side)
    return exact or trade.price


def order_request(co: CopyOrder) -> OrderRequest:
    trade = co.trade
    order_type = trade.order_type or "MARKET"
    price = trigger = None
    if co.kind == CopyOrderKind.TOPUP:
        order_type = "MARKET"
    elif trade.copy_style == CopyStyle.MIRROR:
        price, trigger = _price(trade.price), _price(trade.trigger_price)
    elif order_type == "LIMIT":
        price = _price(_fill_price(trade))
    else:
        order_type = "MARKET"
    return OrderRequest(
        tradingsymbol=trade.tradingsymbol,
        exchange=trade.exchange,
        transaction_type=trade.side,
        quantity=abs(co.computed_quantity),
        product=copy_product(trade.product),
        order_type=order_type,
        price=price,
        trigger_price=trigger,
        variety=VARIETY,
        tag=order_tag(co),
    )


def _skip(co: CopyOrder, reason: str) -> str:
    co.status = CopyOrderStatus.SKIPPED
    co.error_message = reason
    co.save(update_fields=["status", "error_message", "attempts"])
    return "skipped"


def place_copy_order(copy_order_id: int, retries: int = 0) -> str:
    """Place one CopyOrder. Returns a status string. Raises BrokerError on a
    transient failure so the Celery task can retry."""
    with try_lock(PLACE_ORDER, copy_order_id) as acquired:
        if not acquired:
            return "busy"  # another worker is placing it right now
        return _place(copy_order_id, retries)


def _place(copy_order_id: int, retries: int) -> str:
    co = CopyOrder.objects.select_related("trade__account", "account").get(pk=copy_order_id)
    if co.status != CopyOrderStatus.PENDING:
        return co.status  # already handled
    trade = co.trade
    can_retry = retries < settings.COPYTRADING_COPY_MAX_RETRIES

    if co.attempts:
        # An earlier attempt got as far as calling Zerodha. Did it arrive?
        try:
            found = _find_at_broker(co)
        except BrokerError as exc:
            if exc.kind == "transient" and can_retry:
                raise
            return _unconfirmed(co, str(exc))
        if found:
            return _adopt(co, found)

    reason = _why_not(co)
    if reason:
        return _skip(co, reason)
    req = order_request(co)

    # Dry-run: record intent, never touch the broker.
    if AppSettings.load().mode != CopyMode.LIVE:
        co.status = CopyOrderStatus.SIMULATED
        co.is_dry_run = True
        co.broker_order_id = "DRYRUN"
        _remember_placed(co, req)
        co.save()
        broadcast({"type": "copy_order", "status": "simulated",
                   "symbol": trade.tradingsymbol, "qty": co.computed_quantity,
                   "copy": co.account.label})
        return "simulated"

    co.is_dry_run = False
    if not is_market_open(exchange=trade.exchange):
        return _fail(co, "The market closed before this order could be placed.")
    if co.attempts > settings.COPYTRADING_COPY_MAX_RETRIES:
        return _fail(co, co.error_message or "Zerodha did not answer.")

    try:
        allowed = exit_limit(trade, co.account, co.computed_quantity)
    except BrokerError as exc:
        if exc.kind == "transient" and can_retry:
            raise
        return _fail(co, f"Could not check what this account holds. {exc}")
    if allowed < co.computed_quantity:
        reason = limit_exit(co, allowed, co.computed_quantity)
        if not allowed:
            return _skip(co, reason)
        co.computed_quantity = allowed
        req = order_request(co)

    # Saved before calling Zerodha: if we crash or time out from here on, the
    # next attempt knows it must look for the order first.
    co.attempts += 1
    co.save()
    try:
        broker_order_id = get_client(co.account).place_order(req)
    except BrokerError as exc:
        co.error_code = exc.code
        co.error_kind = ErrorKind.TRANSIENT if exc.kind == "transient" else ErrorKind.TERMINAL
        co.error_message = str(exc)
        if exc.kind == "transient" and can_retry:
            co.save()
            raise  # let the Celery task retry
        if exc.unsure:
            co.save()
            return _unconfirmed(co, str(exc))
        return _fail(co, str(exc))

    return _placed(co, broker_order_id, req)


def limit_exit(co: CopyOrder, allowed: int, wanted: int) -> str:
    """Remember that this exit is limited to what the account holds, and say so."""
    trade = co.trade
    others = CopyOrder.objects.filter(trade=trade, account=co.account).exclude(pk=co.pk)
    done = sum(others.values_list("filled_quantity", flat=True))
    CopyPlan.objects.update_or_create(
        trade=trade, account=co.account, defaults={"cap": done + allowed}
    )
    what = f"{trade.side} {wanted} {trade.tradingsymbol}"
    outcome = f"Limited to {allowed}" if allowed else "Not copied"
    reason = (
        f"The master closed a position that '{co.account.label}' doesn't fully hold ({what}). "
        f"{outcome}, so it can't open a new position."
    )
    raise_alert(AlertKind.MISMATCH, reason, account=co.account, dedup_key=f"exit:{co.id}")
    return reason


def _why_not(co: CopyOrder) -> str:
    """Reason this order should no longer be placed, or ""."""
    trade, master = co.trade, co.trade.account
    if AppSettings.load().mode == CopyMode.OFF or trade.finalized:
        return "Copying was turned off before this order was placed."
    if not (master.is_master and master.active and co.account.active) or co.account.is_master:
        return "The master or copy account was changed before this order was placed."
    if (
        co.kind == CopyOrderKind.COPY
        and trade.copy_style == CopyStyle.MIRROR
        and trade.status in ("CANCELLED", "REJECTED")
    ):
        # Master gave up before we placed; the final check tops up any fill.
        return "Master order was cancelled before the copy was placed."
    return ""


def _find_at_broker(co: CopyOrder) -> dict | None:
    """This copy order in the account's order book, found by its tag."""
    tag = order_tag(co)
    for o in get_client(co.account).orders():
        if has_tag(o, tag):
            return o
    return None


def _adopt(co: CopyOrder, o: dict) -> str:
    """An earlier attempt did reach Zerodha: carry on with that order."""
    logger.warning("copy order %s was already placed as %s", co.id, o.get("order_id"))
    return _placed(co, o["order_id"], OrderRequest(
        tradingsymbol=co.trade.tradingsymbol,
        exchange=co.trade.exchange,
        transaction_type=co.trade.side,
        quantity=int(o.get("quantity") or co.computed_quantity),
        order_type=o.get("order_type") or "MARKET",
        price=o.get("price") or None,
        trigger_price=o.get("trigger_price") or None,
    ))


def _placed(co: CopyOrder, broker_order_id: str, req: OrderRequest) -> str:
    co.status = CopyOrderStatus.PLACED
    co.is_dry_run = False
    co.broker_order_id = broker_order_id
    co.error_code = co.error_kind = co.error_message = ""
    _remember_placed(co, req)
    co.save()
    broadcast({"type": "copy_order", "status": "placed", "symbol": co.trade.tradingsymbol,
               "qty": co.computed_quantity, "copy": co.account.label,
               "broker_order_id": broker_order_id})
    return "placed"


def _fail(co: CopyOrder, reason: str) -> str:
    co.status = CopyOrderStatus.FAILED
    co.error_message = reason
    co.save()
    alert_failed(co, reason)
    return "failed"


def _unconfirmed(co: CopyOrder, reason: str) -> str:
    """We can't tell yet whether the order reached Zerodha. Leave it pending:
    requeue_stuck_orders() sends it back here to look again."""
    raise_alert(
        AlertKind.ORDER_FAILED,
        f"Not sure if {co.trade.side} {co.computed_quantity} {co.trade.tradingsymbol} reached "
        f"Zerodha for '{co.account.label}' ({reason}). Checking again; please look at the "
        f"account's orders too.",
        account=co.account,
        dedup_key=f"unsure:{co.id}",
    )
    return "unconfirmed"


def _remember_placed(co: CopyOrder, req: OrderRequest) -> None:
    co.placed_quantity = req.quantity
    co.placed_order_type = req.order_type
    co.placed_price = Decimal(str(req.price)) if req.price is not None else None
    co.placed_trigger_price = (
        Decimal(str(req.trigger_price)) if req.trigger_price is not None else None
    )


def alert_failed(co: CopyOrder, reason: str) -> None:
    trade = co.trade
    what = "Top-up order" if co.kind == CopyOrderKind.TOPUP else "Copy order"
    raise_alert(
        AlertKind.ORDER_FAILED,
        f"{what} FAILED for {trade.side} {co.computed_quantity} {trade.tradingsymbol} "
        f"on '{co.account.label}': {reason}",
        account=co.account,
        dedup_key=f"orderfail:{co.id}",
    )
    broadcast({"type": "copy_order", "status": "failed", "symbol": trade.tradingsymbol,
               "qty": co.computed_quantity, "copy": co.account.label})
