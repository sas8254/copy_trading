"""Regression tests for bugs that could place wrong or duplicate real orders."""

from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import requests
from django.contrib.auth.models import User
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from kiteconnect import exceptions as kex
from knox.models import AuthToken
from rest_framework.test import APIClient

from .brokers.base import BrokerError, OrderRequest
from .brokers.zerodha import ZerodhaClient, _error
from .instruments import round_to_lot
from .market import IST, is_engine_time, is_market_open
from .models import (
    Alert,
    AlertKind,
    CopyMode,
    CopyOrder,
    CopyOrderKind,
    CopyOrderStatus,
    CopyPlan,
    CopyStyle,
    Instrument,
    Trade,
    ZeroQtyPolicy,
)
from .services import accounts as account_service
from .services import dispatch, sync
from .services.reconcile import reconcile
from .tests import CopyTradingTestCase, FakeClient, pos

TIMEOUT = _error("Place order failed", requests.exceptions.ReadTimeout("read timed out"))
DELAY = "copytrading.tasks.place_copy_order.delay"


def not_today(**kw):
    return timezone.now() - timedelta(**kw)


class NeverTwiceTests(CopyTradingTestCase):
    """A timeout or crash must not lead to a second real order."""

    def queue_one(self):
        with patch(DELAY):
            self.master_order(status="COMPLETE", filled=65)
            self.cycle()
        return CopyOrder.objects.get()

    def arrives_then_times_out(self):
        real = FakeClient.place_order

        def place(client, req):
            real(client, req)
            raise TIMEOUT
        return patch.object(FakeClient, "place_order", place)

    @override_settings(COPYTRADING_COPY_MAX_RETRIES=3)
    def test_order_that_arrived_despite_timeout_is_not_sent_again(self):
        co = self.queue_one()
        with self.arrives_then_times_out(), self.assertRaises(BrokerError):
            dispatch.place_copy_order(co.id, 0)
        self.assertEqual(dispatch.place_copy_order(co.id, 1), "placed")
        co.refresh_from_db()
        self.assertEqual((len(FakeClient.placed), co.broker_order_id), (1, "C1"))

    @override_settings(COPYTRADING_COPY_MAX_RETRIES=3)
    def test_order_that_never_arrived_is_sent_again(self):
        co = self.queue_one()
        FakeClient.fail = TIMEOUT
        with self.assertRaises(BrokerError):
            dispatch.place_copy_order(co.id, 0)
        FakeClient.fail = None
        self.assertEqual(dispatch.place_copy_order(co.id, 1), "placed")
        self.assertEqual(len(FakeClient.placed), 1)

    def test_timeout_on_last_try_is_checked_before_calling_it_failed(self):
        co = self.queue_one()
        with self.arrives_then_times_out():
            self.assertEqual(dispatch.place_copy_order(co.id), "unconfirmed")
        self.assertIn("Not sure", Alert.objects.get().message)
        self.assertEqual(dispatch.place_copy_order(co.id), "placed")
        self.assertEqual(len(FakeClient.placed), 1)

    def test_gives_up_when_it_never_arrived_and_retries_are_used_up(self):
        co = self.queue_one()
        FakeClient.fail = TIMEOUT
        dispatch.place_copy_order(co.id)
        self.assertEqual(dispatch.place_copy_order(co.id), "failed")

    def test_lost_task_is_queued_again(self):
        co = self.queue_one()
        CopyOrder.objects.filter(pk=co.pk).update(updated_at=not_today(minutes=2))
        self.cycle()
        self.assertEqual(len(FakeClient.placed), 1)

    def test_which_errors_mean_it_may_have_arrived(self):
        def err(e):
            b = _error("x", e)
            return b.kind, b.unsure
        self.assertEqual(err(requests.exceptions.ReadTimeout("t")), ("transient", True))
        self.assertEqual(err(requests.exceptions.ConnectTimeout("t")), ("transient", False))
        self.assertEqual(err(kex.NetworkException("too many requests", code=429)), ("transient", False))
        self.assertEqual(err(kex.NetworkException("gateway")), ("transient", True))
        self.assertEqual(err(kex.OrderException("margin exceeds")), ("terminal", False))
        self.assertEqual(
            err(kex.OrderException("Order request timed out. Please check the order book")),
            ("transient", True))

    def test_never_copies_its_own_orders(self):
        self.master_order(status="COMPLETE", filled=65)
        self.update_master(tag="copytrade7")
        self.cycle()
        self.assertFalse(Trade.objects.exists())


class OrderDetailsTests(CopyTradingTestCase):
    def sent(self):
        return FakeClient.placed[0][1]

    def test_average_price_is_rounded_to_a_valid_step(self):
        self.master_order(status="COMPLETE", filled=65, price=101, avg=100.0333)
        self.cycle()
        self.assertEqual(self.sent().price, 100.05)

    def test_sell_price_is_rounded_down(self):
        self.master_order(status="COMPLETE", filled=65, price=99, avg=100.0333)
        self.update_master(transaction_type="SELL")
        self.cycle()
        self.assertEqual(self.sent().price, 100.0)

    def test_unknown_price_step_uses_the_masters_limit_price(self):
        Instrument.objects.update(tick_size=0)
        self.master_order(status="COMPLETE", filled=65, price=101, avg=100.0333)
        self.cycle()
        self.assertEqual(self.sent().price, 101.0)

    def test_special_orders_are_copied_as_regular(self):
        for variety in ("amo", "iceberg", "co"):
            with self.subTest(variety):
                FakeClient.reset()
                self.master_order(variety, status="COMPLETE", filled=65)
                self.update_master(variety, variety=variety, product="CO")
                self.cycle()
                self.assertEqual((self.sent().variety, self.sent().product), ("regular", "MIS"))

    def test_nothing_is_placed_after_the_close(self):
        with patch("copytrading.services.dispatch.is_market_open", return_value=False):
            self.master_order(status="COMPLETE", filled=65)
            self.cycle()
        self.assertEqual(FakeClient.placed, [])
        self.assertIn("market closed", Alert.objects.get().message)

    def test_market_protection_is_sent_only_where_needed(self):
        client = ZerodhaClient("k", "s", "t")

        def sent_for(order_type):
            with patch.object(client.kite, "place_order", return_value="1") as place:
                client.place_order(OrderRequest("X", "NFO", "BUY", 1, order_type=order_type))
            return place.call_args.kwargs["market_protection"]
        self.assertEqual([sent_for(t) for t in ("MARKET", "SL-M", "LIMIT", "SL")],
                         [-1, -1, None, None])


class QuantityTests(CopyTradingTestCase):
    def setUp(self):
        super().setUp()
        self.set_multiplier("0.5")

    def set_multiplier(self, m, **kw):
        self.copy.multiplier = Decimal(m)
        for k, v in kw.items():
            setattr(self.copy, k, v)
        self.copy.save()

    def trades(self, *signed_lots):
        """Master trades these lots one by one; returns the copy's net quantity."""
        for lots in signed_lots:
            self.n = getattr(self, "n", 0) + 1
            qty = abs(lots) * 65
            self.master_order(f"M{self.n}", status="COMPLETE", qty=qty, filled=qty,
                              order_type="MARKET", price=0)
            self.update_master(f"M{self.n}", transaction_type="BUY" if lots > 0 else "SELL")
        with override_settings(COPYTRADING_FILL_GRACE_SECONDS=60):
            self.cycle()
        return sum(r.quantity * (1 if r.transaction_type == "BUY" else -1)
                   for _, r in FakeClient.placed) // 65

    def test_copy_gets_out_when_master_exits_in_parts(self):
        self.assertEqual(self.trades(2), 1)
        self.assertEqual(self.trades(-1, -1), 0)

    def test_copy_gets_in_when_master_enters_in_parts(self):
        self.assertEqual(self.trades(1), 0)
        self.assertEqual(self.trades(1), 1)
        self.assertEqual(self.trades(-2), 0)

    def test_flat_master_always_means_flat_copy(self):
        for policy in ZeroQtyPolicy.values:
            for m in ("0.3", "0.5", "0.7", "1.5", "2"):
                for path in ((1, 1, 1, -3), (3, -1, -1, -1), (2, -1, 3, -2, -2), (-1, -2, 1, 2),
                             (1, -3, 2), (5, -2, -2, -1)):
                    with self.subTest(policy=policy, m=m, path=path):
                        FakeClient.reset()
                        Trade.objects.all().delete()
                        self.set_multiplier(m, zero_qty_policy=policy)
                        master = 0
                        for lots in path:
                            copy = self.trades(lots)
                            master += lots
                            self.assertLess(abs(master * Decimal(m) - copy), 1)
                        self.assertEqual((master, copy), (0, 0))

    def test_dry_run_leftovers_do_not_affect_live(self):
        self.set_mode(CopyMode.DRY_RUN)
        self.trades(1)
        self.assertEqual(CopyPlan.objects.get().carry, Decimal("32.5"))
        self.set_mode(CopyMode.LIVE)
        self.assertEqual(self.trades(1), 0)

    def test_cancelled_mirror_order_leaves_no_leftover(self):
        self.set_mode(style=CopyStyle.MIRROR)
        self.master_order(status="OPEN")
        self.cycle()
        self.update_master(status="CANCELLED")
        self.cycle()
        self.assertEqual(CopyPlan.objects.get().carry, 0)

    def test_rounding_is_exact(self):
        self.assertEqual(round_to_lot(650 * Decimal("0.7"), 65), 455)
        self.assertEqual(round_to_lot(100 * Decimal("0.29"), 1), 29)
        self.assertEqual(round_to_lot(Decimal("-97.5"), 65), -65)

    def test_unknown_lot_size_is_not_guessed(self):
        Instrument.objects.all().delete()
        self.trades(1)
        self.assertEqual(FakeClient.placed, [])
        self.assertIn("lot size", Alert.objects.get().message)
        self.set_multiplier("2")  # whole multiples need no lot size
        self.assertEqual(self.trades(1), 2)

    def test_position_check_allows_less_than_a_lot(self):
        FakeClient.positions_by_key = {"mk": [pos("NIFTYFUT", 65)], "ck": [pos("NIFTYFUT", 65)]}
        self.assertEqual(reconcile()["mismatches"], 0)
        FakeClient.positions_by_key["ck"] = [pos("NIFTYFUT", 130)]
        self.assertEqual(reconcile()["mismatches"], 1)


class InProgressTests(CopyTradingTestCase):
    """Real orders already placed are seen through; nothing new is added."""

    def setUp(self):
        super().setUp()
        self.set_mode(style=CopyStyle.MIRROR)
        self.master_order(status="OPEN")
        self.cycle()

    def copy_status(self):
        return FakeClient.books["ck"]["C1"]["status"]

    def assert_followed_to_the_end(self):
        self.update_master(status="CANCELLED")
        self.cycle()
        self.cycle()
        self.assertEqual(self.copy_status(), "CANCELLED")
        self.assertTrue(self.trade().finalized)
        self.assertEqual(len(FakeClient.placed), 1)

    def test_master_logs_in_again(self):
        self.update_master(order_timestamp=not_today(seconds=30))
        account_service.complete_kite_login(self.master, "req")
        self.assert_followed_to_the_end()

    def test_master_is_switched(self):
        account_service.make_master(self.copy)
        self.cycle()
        self.assertEqual(len(FakeClient.placed), 1)  # not copied back to the old master
        self.assert_followed_to_the_end()

    def test_master_is_switched_with_on_fill(self):
        Trade.objects.all().delete()
        FakeClient.reset()
        self.set_mode(style=CopyStyle.ON_FILL)
        self.master_order(status="COMPLETE", filled=65)
        self.cycle()
        account_service.make_master(self.copy)
        self.cycle()
        self.assertEqual([label for label, _ in FakeClient.placed], ["Me"])

    def test_master_is_disabled(self):
        self.master.active = False
        self.master.save()
        self.assert_followed_to_the_end()

    def test_copy_is_disabled(self):
        self.copy.active = False
        self.copy.save()
        self.assert_followed_to_the_end()

    def test_alerts_when_the_copy_cannot_be_cancelled(self):
        self.update_master(status="CANCELLED")
        refused = BrokerError("IP address not allowed", kind="terminal")
        with patch.object(FakeClient, "cancel_order", side_effect=refused):
            self.cycle()
            self.assertFalse(Alert.objects.exists())  # often just a race; try once more
            CopyOrder.objects.update(cancel_requested_at=not_today(seconds=11))
            self.cycle()
        self.assertIn("Could not cancel BUY 130", Alert.objects.get().message)

    def test_live_to_dry_run(self):
        self.set_mode(CopyMode.DRY_RUN)
        self.assert_followed_to_the_end()

    def test_live_to_dry_run_reports_a_gap_instead_of_topping_up(self):
        self.set_mode(CopyMode.DRY_RUN)
        self.update_master(status="COMPLETE", filled_quantity=65)
        for _ in range(3):
            self.cycle()
        self.assertEqual(len(FakeClient.placed), 1)
        self.assertIn("Only 0 of 130", Alert.objects.get().message)

    def test_off_alerts_about_orders_left_open(self):
        self.set_mode(CopyMode.OFF)
        self.cycle()
        self.assertEqual(self.copy_status(), "OPEN")
        self.assertIn("still open on 'Me'", Alert.objects.get().message)

    def test_queued_order_is_dropped_if_the_account_was_disabled(self):
        with patch(DELAY):
            self.master_order("M2", status="OPEN")
            self.cycle()
        self.copy.active = False
        self.copy.save()
        co = CopyOrder.objects.get(status=CopyOrderStatus.PENDING)
        self.assertEqual(dispatch.place_copy_order(co.id), "skipped")

    def test_unfinished_orders_are_reported_after_the_close(self):
        self.update_master(status="COMPLETE", filled_quantity=65)
        with override_settings(COPYTRADING_FILL_GRACE_SECONDS=60):
            self.cycle()
        self.assertEqual(sync.end_of_day_check(), {"unfinished": 1})
        self.assertTrue(self.trade().finalized)
        self.assertTrue(Alert.objects.filter(kind=AlertKind.ENGINE).exists())

    def test_never_filled_orders_are_not_reported_after_the_close(self):
        self.assertEqual(sync.end_of_day_check(), {"unfinished": 0})

    def test_delete_is_refused(self):
        _, token = AuthToken.objects.create(User.objects.create_user("me", password="pw"))
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Token {token}")
        url = f"/api/copytrading/accounts/{self.copy.id}/"
        r = api.delete(url)
        self.assertEqual(r.status_code, 400)
        self.assertIn("in progress", r.data["detail"])
        self.assert_followed_to_the_end()
        self.assertEqual(api.delete(url).status_code, 204)


class SafeguardTests(CopyTradingTestCase):
    def test_one_zerodha_user_cannot_be_two_accounts(self):
        self.master.client_id = "AB1234"
        self.master.save()
        with self.assertRaisesMessage(BrokerError, "already used by 'Mom'"):
            account_service.complete_kite_login(self.copy, "req")  # logs in as AB1234
        _, token = AuthToken.objects.create(User.objects.create_user("me", password="pw"))
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Token {token}")
        url = f"/api/copytrading/accounts/{self.copy.id}/"
        self.assertEqual(api.patch(url, {"client_id": "ab1234"}, format="json").status_code, 400)
        # One Kite app may hold several family members: sharing an API key is fine.
        self.assertEqual(api.patch(url, {"api_key": "mk"}, format="json").status_code, 200)

    def test_products_are_compared_separately(self):
        def held(product, qty):
            p = pos("NIFTYFUT", qty)
            p.product = product
            return p
        FakeClient.positions_by_key = {"mk": [held("MIS", 65), held("NRML", 65)],
                                       "ck": [held("MIS", 130), held("NRML", 130)]}
        self.assertEqual(reconcile()["mismatches"], 0)
        FakeClient.positions_by_key["ck"] = [held("NRML", 260)]
        self.assertEqual(reconcile()["mismatches"], 2)

    def test_crashing_engine_is_not_reported_as_healthy(self):
        from .heartbeat import engine_alive
        from .tasks import poll_master_orders

        with patch("copytrading.services.sync._cycle", side_effect=RuntimeError("boom")):
            poll_master_orders()
        self.assertFalse(engine_alive())
        self.assertIn("boom", Alert.objects.get(kind=AlertKind.ENGINE).message)
        poll_master_orders()
        self.assertTrue(engine_alive())
        self.assertFalse(Alert.objects.filter(resolved=False).exists())

    def test_one_bad_order_does_not_block_the_others(self):
        self.master_order("M1", status="COMPLETE", filled=65)
        self.master_order("M2", status="COMPLETE", filled=65)
        real = sync.settle

        def settle(trade, *a, **kw):
            if trade.broker_order_id == "M1":
                raise RuntimeError("bad")
            return real(trade, *a, **kw)
        with patch("copytrading.services.sync.settle", settle):
            self.cycle()  # both placed; grace 0 cancels the copy of M2
            self.assertEqual(len(FakeClient.cancelled), 1)
        self.assertTrue(Alert.objects.filter(kind=AlertKind.ENGINE).exists())

    def test_order_first_seen_filled_in_mirror_still_gets_one_copy(self):
        self.set_mode(style=CopyStyle.MIRROR)
        self.master_order(status="COMPLETE", filled=65)
        for _ in range(3):
            self.cycle()
        [co] = self.copies()
        self.assertEqual(co.kind, CopyOrderKind.TOPUP)


@override_settings(COPYTRADING_FORCE_MARKET_OPEN=False)
class MarketHoursTests(SimpleTestCase):
    def at(self, hour, minute, day=1):  # 1 January 2027 is a Friday
        return datetime(2027, 1, day, hour, minute, tzinfo=IST)

    def test_shares_and_fno_close_at_different_times(self):
        self.assertTrue(is_market_open(self.at(15, 29), "NSE"))
        self.assertFalse(is_market_open(self.at(15, 30), "NSE"))
        self.assertTrue(is_market_open(self.at(15, 44), "NFO"))
        self.assertFalse(is_market_open(self.at(15, 45), "NFO"))

    def test_engine_runs_a_little_longer(self):
        self.assertTrue(is_engine_time(self.at(15, 49)))
        self.assertFalse(is_engine_time(self.at(15, 50)))
        self.assertFalse(is_engine_time(self.at(9, 14)))
        self.assertFalse(is_engine_time(self.at(11, 0, day=2)))
