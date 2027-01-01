"""A copied exit must never open a position, and a normal exit is never blocked."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from .brokers.base import BrokerError
from .models import (
    Alert,
    AlertKind,
    BrokerAccount,
    CopyMode,
    CopyOrder,
    CopyOrderStatus,
    CopyStyle,
    Trade,
)
from .services import dispatch
from .tests import CopyTradingTestCase, FakeClient, pos

REFUSED = BrokerError("insufficient margin", kind="terminal")
DELAY = "copytrading.tasks.place_copy_order.delay"


@override_settings(COPYTRADING_FILL_GRACE_SECONDS=60)
class ExitTests(CopyTradingTestCase):
    """The copy has multiplier 2; 1 lot = 65."""

    def order(self, order_id, side, lots=1, *, run=True, **kw):
        qty = lots * 65
        fields = {"status": "COMPLETE", "filled": qty, "order_type": "MARKET", "price": 0, **kw}
        self.master_order(order_id, qty=qty, **fields)
        self.update_master(order_id, transaction_type=side)
        if run:
            self.cycle()

    def fill_all(self):
        for o in FakeClient.books.get("ck", {}).values():
            if o["status"] == "OPEN":
                o.update(status="COMPLETE", filled_quantity=o["quantity"])
        self.cycle()

    def sent(self):
        return [(r.transaction_type, r.quantity) for _, r in FakeClient.placed]

    def refused_entry(self, side="BUY", lots=1):
        FakeClient.fail = REFUSED
        self.order("M1", side, lots)
        FakeClient.fail = None

    # --- exits the copy doesn't hold
    def test_exit_after_a_refused_entry_is_not_copied(self):
        self.refused_entry()
        self.order("M2", "SELL")
        self.assertEqual(self.sent(), [])
        self.assertEqual(Trade.objects.filter(finalized=False).count(), 0)
        self.assertIn("Not copied", Alert.objects.get(kind=AlertKind.MISMATCH).message)
        co = CopyOrder.objects.get(trade__broker_order_id="M2")
        self.assertEqual(co.status, CopyOrderStatus.SKIPPED)
        self.cycle()
        self.assertEqual(self.sent(), [])  # no top-up later either

    def test_buying_back_a_short_works_the_same(self):
        self.refused_entry("SELL")
        self.order("M2", "BUY")
        self.assertEqual(self.sent(), [])

    def test_exit_of_a_position_from_before_the_app(self):
        FakeClient.held = {"mk": 65}
        self.order("M1", "SELL")
        self.assertEqual(self.sent(), [])

    def test_exit_after_the_copy_was_closed_by_hand(self):
        FakeClient.held = {"mk": 65, "ck": 0}
        self.order("M1", "SELL")
        self.assertEqual(self.sent(), [])

    def test_exit_is_limited_to_what_the_copy_holds(self):
        FakeClient.held = {"mk": 130, "ck": 65}
        self.order("M1", "SELL", 2)
        self.assertEqual(self.sent(), [("SELL", 65)])
        self.fill_all()
        self.assertEqual(self.sent(), [("SELL", 65)])  # no top-up for the rest
        self.assertTrue(self.trade().finalized)

    def test_two_exits_at_once_share_what_is_held(self):
        FakeClient.held = {"mk": 130, "ck": 130}
        self.copy.multiplier = 3
        self.copy.save()
        self.order("M1", "SELL", run=False)
        self.order("M2", "SELL")
        self.assertEqual(self.sent(), [("SELL", 130)])  # 195 wanted twice, 130 held

    def test_mirrored_exit_is_limited_and_stays_limited(self):
        self.set_mode(style=CopyStyle.MIRROR)
        FakeClient.held = {"mk": 130, "ck": 65}
        self.order("M1", "SELL", status="OPEN", filled=0, order_type="LIMIT", price=100)
        self.assertEqual(self.sent(), [("SELL", 65)])
        self.update_master("M1", quantity=130, price=99)  # master enlarges it
        self.cycle()
        self.cycle()
        self.assertEqual({kw["quantity"] for _, kw in FakeClient.modified}, {65})
        self.assertEqual(FakeClient.books["ck"]["C1"]["price"], 99.0)

    def test_enlarged_mirrored_exit_stops_at_what_is_held(self):
        self.set_mode(style=CopyStyle.MIRROR)
        FakeClient.held = {"mk": 130, "ck": 195}
        self.order("M1", "SELL", status="OPEN", filled=0, order_type="LIMIT", price=100)
        self.assertEqual(self.sent(), [("SELL", 130)])
        self.update_master("M1", quantity=130)
        self.cycle()
        self.cycle()
        self.assertEqual(FakeClient.books["ck"]["C1"]["quantity"], 195)

    # --- normal trading is not held back
    def test_normal_round_trip(self):
        self.order("M1", "BUY")
        self.fill_all()
        self.order("M2", "SELL")
        self.fill_all()
        self.assertEqual(self.sent(), [("BUY", 130), ("SELL", 130)])
        self.assertFalse(Alert.objects.exists())

    def test_opening_a_short_is_copied(self):
        self.order("M1", "SELL")
        self.assertEqual(self.sent(), [("SELL", 130)])

    def test_reversing_a_position_is_copied_in_full(self):
        self.order("M1", "BUY")
        self.fill_all()
        self.order("M2", "SELL", 3)
        self.assertEqual(self.sent()[-1], ("SELL", 390))

    def test_reversing_only_opens_its_own_part(self):
        self.refused_entry()
        self.order("M2", "SELL", 3)  # master: long 1 -> short 2
        self.assertEqual(self.sent(), [("SELL", 260)])
        self.fill_all()
        self.assertEqual(self.sent(), [("SELL", 260)])

    def test_entry_and_exit_seen_in_the_same_pass(self):
        self.order("M1", "BUY", run=False)
        self.order("M2", "SELL")
        self.assertEqual(self.sent(), [("BUY", 130), ("SELL", 130)])

    def test_exit_while_the_copys_entry_is_still_filling(self):
        self.order("M1", "BUY", order_type="LIMIT", price=100)
        self.order("M2", "SELL")
        self.assertEqual(self.sent(), [("BUY", 130), ("SELL", 130)])

    def test_stop_loss_is_mirrored_while_the_entry_is_still_filling(self):
        self.set_mode(style=CopyStyle.MIRROR)
        self.order("M1", "BUY", status="OPEN", filled=0, order_type="LIMIT", price=100)
        self.update_master("M1", status="COMPLETE", filled_quantity=65, average_price=100)
        self.order("M2", "SELL", status="TRIGGER PENDING", filled=0, order_type="SL",
                   price=89, trigger=90)
        self.assertEqual(self.sent(), [("BUY", 130), ("SELL", 130)])

    def test_stop_and_target_are_both_mirrored(self):
        self.set_mode(style=CopyStyle.MIRROR)
        FakeClient.held = {"mk": 65, "ck": 130}
        self.order("M1", "SELL", status="TRIGGER PENDING", filled=0, order_type="SL",
                   price=89, trigger=90)
        self.order("M2", "SELL", status="OPEN", filled=0, order_type="LIMIT", price=120)
        self.assertEqual(self.sent(), [("SELL", 130), ("SELL", 130)])

    def test_exit_in_parts_with_top_up(self):
        FakeClient.held = {"mk": 65, "ck": 130}
        self.order("M1", "SELL", order_type="LIMIT", price=100)
        FakeClient.books["ck"]["C1"]["filled_quantity"] = 65
        with override_settings(COPYTRADING_FILL_GRACE_SECONDS=0):
            self.cycle()
            self.cycle()
        self.assertEqual(self.sent(), [("SELL", 130), ("SELL", 65)])

    def test_order_times_decide_what_the_master_held(self):
        """An older limit order that fills after a newer one."""
        now = timezone.now()
        self.order("M1", "SELL", run=False)
        self.order("M2", "BUY", run=False)
        self.update_master("M1", exchange_update_timestamp=now)
        self.update_master("M2", exchange_update_timestamp=now - timedelta(seconds=20))
        self.cycle()
        held = dict(Trade.objects.values_list("broker_order_id", "position_before"))
        self.assertEqual(held, {"M1": 65, "M2": 0})

    def test_positions_that_trail_the_order_list(self):
        late = [pos("NIFTYFUT", 0)]
        late[0].product = "NRML"
        real, calls = FakeClient.positions, []

        def positions(client):
            calls.append(1)
            return late if len(calls) == 1 else real(client)
        with patch.object(FakeClient, "positions", positions):
            self.order("M1", "BUY")
        self.assertEqual(self.trade().position_before, 0)
        self.assertEqual(self.sent(), [("BUY", 130)])

    def test_converted_position(self):
        """Bought as MIS, converted to NRML, then sold as NRML."""
        mis, nrml = pos("NIFTYFUT", 0), pos("NIFTYFUT", 0)
        mis.product, nrml.product = "MIS", "NRML"
        FakeClient.positions_by_key = {"mk": [mis, nrml]}
        self.order("M1", "BUY", run=False)
        self.update_master("M1", product="MIS")
        self.order("M2", "SELL")
        self.assertEqual(Trade.objects.get(broker_order_id="M2").position_before, 65)

    def test_entry_is_copied_even_if_positions_stay_out_of_date(self):
        FakeClient.positions_by_key = {"mk": []}
        self.order("M1", "BUY")
        self.assertEqual(self.trade().position_before, 0)
        self.assertEqual(self.sent(), [("BUY", 130)])

    # --- Zerodha not answering
    def test_master_positions_unavailable_waits_for_the_next_pass(self):
        down = BrokerError("down", kind="transient")
        with patch.object(FakeClient, "positions", side_effect=down):
            self.order("M1", "BUY")
        self.assertFalse(Trade.objects.exists())
        self.cycle()
        self.assertEqual(self.sent(), [("BUY", 130)])

    @override_settings(COPYTRADING_COPY_MAX_RETRIES=1)
    def test_copy_positions_unavailable_retries_then_alerts(self):
        FakeClient.held = {"mk": 65, "ck": 130}
        with patch(DELAY):
            self.order("M1", "SELL")
        co = CopyOrder.objects.get()
        with patch.object(FakeClient, "positions",
                          side_effect=BrokerError("down", kind="transient")):
            with self.assertRaises(BrokerError):
                dispatch.place_copy_order(co.id, 0)
            self.assertEqual(dispatch.place_copy_order(co.id, 1), "failed")
        self.assertEqual(self.sent(), [])
        self.assertIn("what this account holds", Alert.objects.get().message)

    def test_dry_run_makes_no_extra_calls(self):
        self.set_mode(CopyMode.DRY_RUN)
        with patch.object(FakeClient, "positions", side_effect=AssertionError):
            self.order("M1", "SELL")
        self.assertEqual(CopyOrder.objects.get().status, CopyOrderStatus.SIMULATED)

    def test_fractional_multipliers_are_never_cut_short(self):
        for m in ("0.3", "0.5", "1.5", "2"):
            for path in ((3, -1, -1, -1), (1, 1, -2), (-2, 1, 1), (2, -3, 1), (1, -3, 2)):
                with self.subTest(m=m, path=path):
                    FakeClient.reset()
                    Trade.objects.all().delete()
                    Alert.objects.all().delete()
                    BrokerAccount.objects.filter(pk=self.copy.pk).update(multiplier=Decimal(m))
                    for i, lots in enumerate(path):
                        self.order(f"P{i}", "BUY" if lots > 0 else "SELL", abs(lots))
                        self.fill_all()
                    self.assertFalse(Alert.objects.filter(kind=AlertKind.MISMATCH).exists())
                    net = sum(o["filled_quantity"] * (1 if o["transaction_type"] == "BUY" else -1)
                              for o in FakeClient.books.get("ck", {}).values())
                    self.assertEqual(net, 0)
