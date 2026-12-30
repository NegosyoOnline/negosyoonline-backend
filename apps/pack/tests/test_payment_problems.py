"""The Subscriber's Xendit payment-problem tool (ClickUp z8uq9mbbkk, Coach Ed 2026-12-06): M1 wrong amount,
M2 contact conflict, L late payment. Fake Xendit only, no network, nothing charged or refunded."""
from decimal import Decimal

from django.test import override_settings

from apps.pack import api as storefront_api, constants as C, xendit
from apps.pack.models import ImmutableRecordError, PackOrder, PackPaymentResolution
from apps.pack.tests.owner_base import OwnerTestCase, make_order
from apps.pack.tests.xendit_base import API_KEY, FERNET_KEY, give_key
from apps.payments import fake_xendit
from apps.payments.xendit_client import InvoiceState

REASON = "The buyer messaged me on Facebook."
REF = "refund-ref-001"
_n = [0]


def problem_order(site, case=C.CASE_AMOUNT, *, with_invoice=False, taken_by=None, amount="1000", **kw):
    """A Xendit order held in xendit_mismatch with no member yet (as apply_state leaves it). `taken_by`: a
    member whose mobile and email the buyer's contact collides with (M2)."""
    _n[0] += 1
    n = _n[0]
    order = PackOrder.objects.create(
        site=site, order_number=f"SMP8{n:04d}", price_centavos=C.PRICE_CENTAVOS, buyer_name=f"Buyer {n}",
        buyer_mobile=taken_by.mobile if taken_by else f"+63917555{n:04d}",
        buyer_email=taken_by.email if taken_by else f"buyer{n}@buyer.test",
        payment_method=C.XENDIT, payment_status=C.XENDIT_MISMATCH, idempotency_key=f"prob-{n}",
        xendit_external_id=f"np-{site.pk}-{n:024d}", **kw,
    )
    if with_invoice:
        doc = fake_xendit.call(API_KEY, "POST", "/v2/invoices", payload={
            "external_id": order.xendit_external_id, "amount": float(C.PRICE_CENTAVOS / 100),
            "invoice_duration": 3600, "success_redirect_url": "", "failure_redirect_url": "",
        })
        order.xendit_invoice_id = doc["id"]
        order.save(update_fields=["xendit_invoice_id"])
    if case == C.CASE_CONTACT:
        order.add_event(C.EVENT_XENDIT_MISMATCH, new={"reason": "contact_in_use", "field": "mobile"})
    else:
        order.add_event(C.EVENT_XENDIT_MISMATCH, new={"amount": amount, "currency": "PHP"})
    return order


def late_order(site, status=C.VERIFIED):
    order = make_order(site, status=status)[0]
    PackOrder.objects.filter(pk=order.pk).update(payment_method=C.XENDIT, xendit_external_id=f"np-{order.pk}-late")
    order.refresh_from_db()
    event = order.add_event(C.EVENT_XENDIT_SUPERSEDED, new={"invoice_id": "inv-late-1", "second_invoice": True})
    return order, event


@override_settings(XENDIT_ENABLED=True, XENDIT_FAKE=True, PAYMENT_CREDENTIALS_KEY=FERNET_KEY)
class PaymentProblemTests(OwnerTestCase):
    def setUp(self):
        super().setUp()
        fake_xendit.reset()
        give_key(self.site)

    def purl(self, tail=""):
        return f"/v1/sites/{self.site_id}/pack/payment-problems/{tail}"

    def act(self, order, action, **body):
        allowed = {"recheck": set(), "accept": set(), "contact": {"new_mobile", "new_email"},
                   "close": {"outcome", "xendit_reference", "event_id"}}[action]
        body = {k: v for k, v in body.items() if k in allowed or k in ("state_version", "reason")}
        body.setdefault("state_version", order.state_version)
        body.setdefault("reason", REASON)
        return self.send("post", self.purl(f"{order.public_id}/{action}/"), body)

    def close(self, order, outcome="refunded", ref=REF, **body):
        return self.act(order, "close", outcome=outcome, xendit_reference=ref, **body)

    def cards(self):
        return self.get(self.purl()).json()

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.json()["error"]["code"], code)

    # ---- the list ----

    def test_lists_m1_m2_and_late_cards_and_nothing_else(self):
        m1, m2 = problem_order(self.site), problem_order(self.site, C.CASE_CONTACT)
        late, event = late_order(self.site)
        PackOrder.objects.filter(pk=problem_order(self.site).pk).update(payment_status=C.AWAITING_XENDIT)
        make_order(self.site)  # a bank order
        body = self.cards()
        self.assertEqual(body["count"], 3)
        by_id = {(c["id"], c["case"]): c for c in body["cards"]}
        self.assertEqual(set(by_id), {(m1.public_id, "amount_mismatch"), (m2.public_id, "contact_conflict"),
                                      (late.public_id, "late_payment")})
        card = by_id[(m1.public_id, "amount_mismatch")]
        self.assertEqual(card["actions"], ["recheck", "accept", "close"])
        self.assertEqual(card["reported"]["amount_centavos"], 100000)
        self.assertIn("Paid ₱1,000", card["problem"])
        self.assertEqual(by_id[(m2.public_id, "contact_conflict")]["actions"], ["recheck", "contact", "close"])
        late_card = by_id[(late.public_id, "late_payment")]
        self.assertEqual((late_card["actions"], late_card["close_outcomes"], late_card["event_id"]),
                         (["close"], ["refunded"], event.pk))

    def test_orders_list_is_unchanged_by_problems(self):
        problem_order(self.site)
        late_order(self.site)
        ids = [o["id"] for o in self.get(self.url()).json()["orders"]]
        self.assertEqual(len(ids), 1)  # only the verified late-payment order, as before
        self.assertEqual(self.get(self.url("?filter=to_review")).json()["orders"], [])

    def test_another_sites_problems_are_not_listed_and_404_on_actions(self):
        ben, bens_site, _, _ = self.other_site()
        theirs = problem_order(bens_site)
        self.assertEqual(self.cards()["count"], 0)
        for action in ("recheck", "accept", "contact", "close"):
            res = self.act(theirs, action, outcome="refunded", xendit_reference=REF, new_email="x@buyer.test")
            self.assertEqual(res.status_code, 404, action)
        theirs.refresh_from_db()
        self.assertEqual(theirs.payment_status, C.XENDIT_MISMATCH)

    def test_signed_out_and_foreign_site(self):
        self.client.cookies.clear()
        self.assertEqual(self.get(self.purl()).status_code, 401)

    # ---- refusals common to every action ----

    def test_stale_state_version_is_409_and_changes_nothing(self):
        order = problem_order(self.site, with_invoice=True)
        for action in ("recheck", "accept", "contact", "close"):
            res = self.act(order, action, state_version=order.state_version + 5, outcome="refunded",
                           xendit_reference=REF, new_email="a@buyer.test")
            self.error(res, 409, "stale")
        self.assertEqual(PackPaymentResolution.objects.count(), 0)

    def test_missing_or_short_reason_is_400(self):
        order = problem_order(self.site, with_invoice=True)
        for reason in ("", "   ", "too short"):
            for action in ("recheck", "accept", "close"):
                res = self.act(order, action, reason=reason, outcome="refunded", xendit_reference=REF)
                self.error(res, 400, "reason_required")
        res = self.act(order, "contact", reason="", new_email="a@buyer.test")
        self.error(res, 400, "reason_required")
        self.assertEqual(PackPaymentResolution.objects.count(), 0)

    def test_close_needs_a_reference_and_a_valid_outcome(self):
        order = problem_order(self.site)
        self.error(self.close(order, ref=""), 400, "reference_required")
        self.error(self.close(order, ref="   "), 400, "reference_required")
        self.error(self.close(order, outcome="gone"), 400, "invalid_outcome")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.XENDIT_MISMATCH)

    def test_an_order_that_is_not_held_is_a_wrong_status_409(self):
        order = problem_order(self.site, with_invoice=True)
        PackOrder.objects.filter(pk=order.pk).update(payment_status=C.AWAITING_XENDIT)
        order.refresh_from_db()
        for action in ("recheck", "accept", "contact", "close"):
            res = self.act(order, action, outcome="refunded", xendit_reference=REF, new_email="a@buyer.test")
            self.error(res, 409, "wrong_status")

    # ---- accept (M1) ----

    def test_accept_a_short_payment_verifies_through_the_normal_path(self):
        order = problem_order(self.site)
        res = self.act(order, "accept")
        self.assertEqual(res.status_code, 200, res.content)
        body = res.json()
        self.assertEqual((body["action"], body["payment_status"], body["resolved"], body["count"]),
                         ("accepted_as_paid", "verified", True, 0))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertIsNotNone(order.member_id)  # the member is made now
        self.assertEqual((order.buyer_mobile, order.buyer_email), ("", ""))
        self.assertIsNotNone(order.benefits_active_at)
        self.assertIsNotNone(order.paid_at)
        self.assertTrue(order.events.filter(kind=C.EVENT_XENDIT_PAID).exists())
        row = PackPaymentResolution.objects.get()
        self.assertEqual((row.case, row.action, row.result_status, row.reason, row.reported_amount_centavos),
                         ("amount_mismatch", "accepted_as_paid", "verified", REASON, 100000))
        self.assertEqual((row.actor_type, row.price_centavos), ("subscriber", C.PRICE_CENTAVOS))
        self.assertIn(order.public_id, [o["id"] for o in self.get(self.url()).json()["orders"]])  # now an order

    def test_accept_an_overpayment(self):
        order = problem_order(self.site, amount="5000")
        self.assertEqual(self.act(order, "accept").status_code, 200)
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.price_centavos), (C.VERIFIED, C.PRICE_CENTAVOS))

    def test_accept_refused_for_a_contact_conflict_case(self):
        order = problem_order(self.site, C.CASE_CONTACT)
        self.error(self.act(order, "accept"), 409, "wrong_case")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.XENDIT_MISMATCH)

    def test_accept_when_the_member_cannot_be_made_turns_the_case_into_a_contact_conflict(self):
        holder = make_order(self.site)[0].member
        order = problem_order(self.site, taken_by=holder)
        self.error(self.act(order, "accept"), 409, "contact_conflict")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.XENDIT_MISMATCH)
        self.assertIsNone(order.member_id)
        self.assertEqual(PackPaymentResolution.objects.count(), 0)
        card = next(c for c in self.cards()["cards"] if c["id"] == order.public_id)
        self.assertEqual(card["case"], "contact_conflict")  # now M2

    # ---- contact (M2) ----

    def test_contact_fix_makes_the_member_and_verifies(self):
        holder = make_order(self.site)[0].member
        order = problem_order(self.site, C.CASE_CONTACT, taken_by=holder)
        res = self.act(order, "contact", new_mobile="09171230001", new_email="Fresh@Buyer.test")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["payment_status"], "verified")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertEqual((order.member.mobile, order.member.email), ("+639171230001", "fresh@buyer.test"))
        row = PackPaymentResolution.objects.get()
        self.assertEqual((row.case, row.action), ("contact_conflict", "contact_fixed_accepted"))
        event = order.events.get(kind=C.EVENT_PROBLEM_CONTACT_FIXED)
        self.assertEqual(event.new["changed"], ["email", "mobile"])
        self.assertNotIn("fresh@buyer.test", str(event.new))  # no contact in the audit event

    def test_contact_fix_still_taken_is_refused_and_changes_nothing(self):
        holder = make_order(self.site)[0].member
        order = problem_order(self.site, C.CASE_CONTACT, taken_by=holder)
        before = order.state_version
        res = self.act(order, "contact", new_email="other@buyer.test")  # the mobile is still the holder's
        self.error(res, 409, "contact_in_use")
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.state_version, order.buyer_email),
                         (C.XENDIT_MISMATCH, before, holder.email))
        self.assertIsNone(order.member_id)
        self.assertEqual(PackPaymentResolution.objects.count(), 0)

    def test_contact_fix_input_checks(self):
        order = problem_order(self.site, C.CASE_CONTACT)
        self.error(self.act(order, "contact"), 422, "nothing_to_change")
        res = self.act(order, "contact", new_mobile="12345", new_email="not-an-email")
        self.error(res, 422, "invalid_contact")
        self.assertEqual(set(res.json()["error"]["fields"]), {"new_mobile", "new_email"})

    def test_contact_fix_refuses_an_overseas_mobile(self):
        """ORDER-CONTACT-COUNTRY widened the order popup only; this route stays Philippine-only."""
        order = problem_order(self.site, C.CASE_CONTACT)
        res = self.act(order, "contact", new_mobile="+14155550123")  # made-up
        self.error(res, 422, "invalid_contact")
        self.assertEqual(set(res.json()["error"]["fields"]), {"new_mobile"})
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.XENDIT_MISMATCH)

    def test_contact_refused_for_an_amount_case(self):
        order = problem_order(self.site)
        self.error(self.act(order, "contact", new_email="a@buyer.test"), 409, "wrong_case")

    # ---- recheck ----

    def test_recheck_with_the_correct_amount_now_verifies(self):
        order = problem_order(self.site, with_invoice=True)
        fake_xendit.pay(order.xendit_invoice_id)  # Xendit now reports the full price
        res = self.act(order, "recheck")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual((res.json()["payment_status"], res.json()["outcome"]), ("verified", "applied"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertEqual(PackPaymentResolution.objects.get().action, "rechecked")
        self.assertEqual(fake_xendit.calls[-1][0], "GET")  # a read only

    def test_recheck_still_wrong_keeps_it_listed_and_records_the_check(self):
        order = problem_order(self.site, with_invoice=True)
        fake_xendit.pay(order.xendit_invoice_id, amount=1000)
        res = self.act(order, "recheck")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual((res.json()["payment_status"], res.json()["resolved"], res.json()["outcome"]),
                         ("xendit_mismatch", False, "amount_mismatch"))
        self.assertEqual(self.cards()["count"], 1)
        self.assertEqual(PackPaymentResolution.objects.get().result_status, C.XENDIT_MISMATCH)

    def test_recheck_without_a_key_or_invoice_is_503(self):
        order = problem_order(self.site)  # no invoice id stored
        self.error(self.act(order, "recheck"), 503, "xendit_unavailable")

    def test_the_tool_never_calls_a_xendit_write(self):
        order = problem_order(self.site, with_invoice=True)
        fake_xendit.pay(order.xendit_invoice_id)
        fake_xendit.calls.clear()
        self.act(order, "recheck")
        self.assertTrue(all(method == "GET" for method, _ in fake_xendit.calls), fake_xendit.calls)

    # ---- close ----

    def test_close_refunded_and_not_collected_are_terminal(self):
        for outcome, action in (("refunded", "closed_refunded"), ("not_collected", "closed_not_collected")):
            order = problem_order(self.site, C.CASE_CONTACT if outcome == "refunded" else C.CASE_AMOUNT)
            res = self.close(order, outcome)
            self.assertEqual(res.status_code, 200, res.content)
            self.assertEqual((res.json()["payment_status"], res.json()["action"]), ("xendit_closed", action))
            order.refresh_from_db()
            self.assertEqual(order.payment_status, C.XENDIT_CLOSED)
            row = PackPaymentResolution.objects.get(order=order)
            self.assertEqual((row.action, row.xendit_reference, row.reason), (action, REF, REASON))
            self.assertNotIn(order.public_id, [c["id"] for c in self.cards()["cards"]])
            self.assertNotIn(order.public_id, [o["id"] for o in self.get(self.url()).json()["orders"]])
            for again in ("recheck", "accept", "contact", "close"):  # nothing leaves xendit_closed
                res = self.act(order, again, outcome="refunded", xendit_reference=REF, new_email="a@buyer.test",
                               state_version=order.state_version)
                self.error(res, 409, "wrong_status")
            order.refresh_from_db()
            self.assertEqual(order.payment_status, C.XENDIT_CLOSED)

    def test_closed_is_not_live_so_the_buyer_may_order_again(self):
        self.assertNotIn(C.XENDIT_CLOSED, C.LIVE_STATUSES)
        self.assertIn(C.XENDIT_CLOSED, C.XENDIT_UNPAID)

    def test_buyer_status_shows_not_accepted_never_paid(self):
        order = problem_order(self.site)
        self.assertEqual(self.close(order).status_code, 200)
        order.refresh_from_db()
        self.assertEqual(storefront_api.status_name(order), "not_accepted")

    # ---- webhook on a closed order ----

    def test_a_late_payment_on_a_closed_order_changes_nothing_and_becomes_a_late_card(self):
        order = problem_order(self.site)
        self.assertEqual(self.close(order, "not_collected").status_code, 200)
        order.refresh_from_db()
        version = order.state_version
        state = InvoiceState(external_id=order.xendit_external_id, invoice_id="inv-after-close", status="PAID",
                             amount=Decimal(C.PRICE_CENTAVOS) / 100, currency="PHP")
        outcome, _ = xendit.apply_state(self.site, state)
        self.assertEqual(outcome, "superseded")
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.state_version, order.member_id),
                         (C.XENDIT_CLOSED, version, None))
        event = order.events.filter(kind=C.EVENT_XENDIT_SUPERSEDED).get()
        self.assertEqual(event.new, {"invoice_id": "inv-after-close", "order_closed": True})
        card = next(c for c in self.cards()["cards"] if c["event_id"] == event.pk)
        self.assertEqual(card["case"], "late_payment")

    # ---- late payments (L) ----

    def test_close_late_refunded_leaves_the_order_unchanged_and_removes_the_card(self):
        order, event = late_order(self.site)
        version = order.state_version
        res = self.close(order, event_id=event.pk)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual((res.json()["action"], res.json()["payment_status"], res.json()["count"]),
                         ("late_refunded", "verified", 0))
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.state_version), (C.VERIFIED, version))
        row = PackPaymentResolution.objects.get()
        self.assertEqual((row.case, row.source_event_id, row.xendit_reference), ("late_payment", event.pk, REF))
        self.assertTrue(order.events.filter(kind=C.EVENT_PROBLEM_LATE_REFUNDED).exists())
        self.assertEqual(self.cards()["count"], 0)
        self.error(self.close(order, event_id=event.pk), 409, "wrong_status")

    def test_late_payment_can_only_be_closed_as_refunded(self):
        order, event = late_order(self.site)
        self.error(self.close(order, "not_collected", event_id=event.pk), 400, "invalid_outcome")
        self.assertEqual(PackPaymentResolution.objects.count(), 0)

    def test_two_late_events_are_two_cards_resolved_one_at_a_time(self):
        order, first = late_order(self.site)
        second = order.add_event(C.EVENT_XENDIT_SUPERSEDED, new={"invoice_id": "inv-late-2"})
        self.assertEqual(self.cards()["count"], 2)
        self.assertEqual(self.close(order, event_id=first.pk).status_code, 200)
        cards = self.cards()["cards"]
        self.assertEqual([c["event_id"] for c in cards], [second.pk])
        self.assertEqual(self.close(order, event_id=second.pk).status_code, 200)
        self.assertEqual(self.cards()["count"], 0)

    def test_an_event_of_another_order_is_404(self):
        order, _ = late_order(self.site)
        _, other_event = late_order(self.site)
        self.error(self.close(order, event_id=other_event.pk), 404, "not_found")

    # ---- the audit rows ----

    def test_resolution_rows_cannot_be_edited_or_deleted(self):
        order = problem_order(self.site)
        self.assertEqual(self.close(order).status_code, 200)
        row = PackPaymentResolution.objects.get()
        row.reason = "changed"
        with self.assertRaises(ImmutableRecordError):
            row.save()
        with self.assertRaises(ImmutableRecordError):
            row.delete()
        with self.assertRaises(ImmutableRecordError):
            PackPaymentResolution.objects.all().update(reason="x")
        with self.assertRaises(ImmutableRecordError):
            PackPaymentResolution.objects.all().delete()
        self.assertEqual(PackPaymentResolution.objects.get().reason, REASON)
