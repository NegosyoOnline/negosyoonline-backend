"""PACK-SUCCESS-THEN-LOGIN (z8uq9n1fhf): the Xendit return address carries a signed reference to one
order, and payment-status/ answers that order's status and package for it and, once it is paid, the box
`paid`: package name, amount, order number and time paid, and no personal data. `recheck` is the server's final word before the storefront offers a new checkout."""
import json
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.core import signing
from django.core.cache import cache, caches
from django.core.cache.backends.locmem import LocMemCache
from django.test import override_settings
from django.utils import timezone
from django_redis import get_redis_connection
from django_redis.cache import RedisCache

from apps.members.models import MemberSession
from apps.pack import api, constants as C, resolution, return_ref, xendit
from apps.pack.models import CheckoutToken, PackOrder
from apps.pack.tests.base import BASE, EMAIL, HOST, MOBILE, NAME, OTHER_HOST, SECRET, VISITOR
from apps.pack.tests.test_affiliate_upgrade import AffiliateCase
from apps.pack.tests.test_upgrade_sale import AMOUNT, INSIDE, PRICE, at
from apps.pack.tests.xendit_base import API_KEY, XenditPackCase, fake_xendit, give_key
from apps.payments import reconcile, xendit_client
from apps.payments.models import SitePaymentSettings

PACKAGES = ("sale_a", "sale_b", "regular")
NAMES = {
    "sale_a": "Sante Membership Package A", "sale_b": "Sante Membership Package B",
    "regular": "Sante Membership Package",
}
PAID_KEYS = {"package_name", "amount_centavos", "order_number", "paid_at"}
EXPIRED_BODY = {"error": {"code": "checkout_expired", "message": C.MSG_CHECKOUT_EXPIRED}}


def stored_in_cache():
    """What the cache really holds: {raw key: [raw value bytes]}, read past the cache API."""
    backend = caches["default"]
    if isinstance(backend, LocMemCache):
        return {key.encode(): [value] for key, value in backend._cache.items()}  # values are pickles
    if not isinstance(backend, RedisCache):
        raise AssertionError(f"cannot read what {type(backend).__name__} stores")
    redis = get_redis_connection("default")
    read = {
        b"none": lambda key: [],  # expired since the scan
        b"string": lambda key: [redis.get(key) or b""],
        b"list": lambda key: redis.lrange(key, 0, -1),
        b"set": lambda key: list(redis.smembers(key)),
        b"zset": lambda key: redis.zrange(key, 0, -1),
        b"hash": lambda key: [part for pair in redis.hgetall(key).items() for part in pair],
        b"stream": lambda key: [part for _, fields in redis.xrange(key) for pair in fields.items() for part in pair],
    }
    return {key: read[redis.type(key)](key) for key in redis.scan_iter()}  # every key of this database


class Case(XenditPackCase):
    def order_of(self, package="regular", **contact):
        """A Xendit order of this package: (raw token, order)."""
        token = self.start(**contact)
        with at(INSIDE), self.captureOnCommitCallbacks(execute=True):
            response = self.place_xendit(token, package=package)
        self.assertEqual(response.status_code, 200, response.content)
        return token, PackOrder.objects.get(order_number=response.json()["order_number"])

    def second_order(self):
        return self.order_of(full_name="Juan Cruz", mobile="09181234567", email="juan@buyer.test")

    def ref_of(self, order):
        """The reference as Xendit sends it back: out of the invoice's success address."""
        order.refresh_from_db()
        url = fake_xendit.get(order.xendit_invoice_id)["success_redirect_url"]
        return parse_qs(urlsplit(url).query)["o"][0]

    def ask(self, ref="", token="", host=HOST, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            return self.post("payment-status/", host=host, token=token, order_ref=ref, **fields)

    def by_ref(self, payment_status, package="regular", retry_ok=False, order=None):
        """The whole answer by reference. A paid one needs its `order`, to say what the box must hold."""
        self.assertEqual(payment_status == "paid", order is not None)
        return {"payment_status": payment_status, "package": package, "order_number": "", "pay_url": None,
                "via": "ref", "retry_ok": retry_ok, "paid": None if order is None else self.box(order), "funnel": ""}

    def box(self, order):
        order.refresh_from_db()
        return {
            "package_name": NAMES[order.package], "amount_centavos": order.price_centavos,
            "order_number": order.order_number,
            "paid_at": order.paid_at.isoformat() if order.paid_at else None,
        }

    def assert_answer(self, response, expected):
        self.assertEqual((response.status_code, response.json()), (200, expected))

    def assert_expired(self, response):
        self.assertEqual((response.status_code, response.json()), (409, EXPIRED_BODY))

    def expire_token(self, raw):
        CheckoutToken.objects.filter(pk=self.token_row(raw).pk).update(expires_at=timezone.now() - timedelta(seconds=1))

    def pay(self, order):
        self.pay_in_fake(order)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.webhook(order).status_code, 200)

    def set_status(self, order, value):
        PackOrder.objects.filter(pk=order.pk).update(payment_status=value)


class ReturnAddressTests(Case):
    def test_both_addresses_carry_the_reference_on_the_sites_public_host(self):
        _, order = self.order_of()
        doc = self.invoice_of(order)
        ref = self.ref_of(order)
        base = f"https://{HOST}{C.RETURN_PATH}?o={ref}"
        self.assertEqual(doc["success_redirect_url"], base)
        self.assertEqual(doc["failure_redirect_url"], base + "&r=failed")
        self.assertRegex(ref, r"^[A-Za-z0-9_.:-]+$")  # needs no escaping in a query string
        self.assertLess(len(doc["failure_redirect_url"]), 255)

    def test_the_reference_names_only_the_order_and_site(self):
        _, order = self.order_of()
        data = signing.loads(self.ref_of(order), salt=return_ref.SALT)
        self.assertEqual(data, {"o": order.public_id, "s": self.site.pk})

    def test_the_host_never_comes_from_the_request(self):
        token = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                BASE + "place/", {"host": HOST, "visitor_ip": VISITOR, "token": token, "submit_key": "k",
                                  "pay_method": "xendit", "source_url": "https://evil.example/"},
                secure=True, HTTP_X_FORWARDED_HOST="evil.example", HTTP_AUTHORIZATION=f"Bearer {SECRET}",
            )
        order = PackOrder.objects.get(order_number=response.json()["order_number"])
        self.assertEqual(urlsplit(self.invoice_of(order)["success_redirect_url"]).netloc, HOST)

    def test_no_public_host_means_no_address(self):
        _, order = self.order_of()
        with mock.patch("apps.sites.custom_hosts.public_base_url", return_value=""):
            self.assertEqual(xendit.return_url(order), "")


class ByReferenceTests(Case):
    def test_each_package_waiting_then_paid(self):
        for index, package in enumerate(PACKAGES):
            with self.subTest(package=package):
                _, order = self.order_of(
                    package, full_name=f"Buyer {index}", mobile=f"0917000000{index}", email=f"b{index}@buyer.test")
                self.assertEqual(order.price_centavos, PRICE[package])
                ref = self.ref_of(order)
                self.assert_answer(self.ask(ref), self.by_ref("waiting", package))
                self.pay(order)
                self.assert_answer(self.ask(ref), self.by_ref("paid", package, order=order))

    def test_each_other_status(self):
        for index, (status, word) in enumerate((
            (C.XENDIT_EXPIRED, "expired"), (C.XENDIT_MISMATCH, "mismatch"), (C.XENDIT_CLOSED, "not_accepted"),
            (C.PENDING_REVIEW, "under_review"), (C.REJECTED, "needs_attention"),
        )):
            with self.subTest(status=status):
                _, order = self.order_of(mobile=f"0917000001{index}", email=f"s{index}@buyer.test")
                self.set_status(order, status)
                self.assert_answer(self.ask(self.ref_of(order)), self.by_ref(word))

    def test_no_invoice_has_no_pay_link_and_retry_is_ignored(self):
        _, order = self.order_of()
        ref = self.ref_of(order)
        PackOrder.objects.filter(pk=order.pk).update(xendit_invoice_id="", xendit_invoice_url="")
        calls = len(fake_xendit.calls)
        self.assert_answer(self.ask(ref, retry=True), self.by_ref("no_invoice"))
        self.assertEqual(len(fake_xendit.calls), calls)

    def test_a_waiting_order_is_read_at_xendit_once_per_window(self):
        _, order = self.order_of()
        ref = self.ref_of(order)
        self.pay_in_fake(order)  # no webhook
        self.assert_answer(self.ask(ref), self.by_ref("paid", order=order))
        _, other = self.second_order()
        calls = len(fake_xendit.calls)
        for _ in range(3):
            self.ask(self.ref_of(other))
        self.assertEqual(len(fake_xendit.calls), calls + 1)

    def test_it_works_after_the_token_expired_or_with_no_token(self):
        token, order = self.order_of("sale_a")
        self.expire_token(token)
        for raw in (token, "", "junk"):
            self.assert_answer(self.ask(self.ref_of(order), token=raw), self.by_ref("waiting", "sale_a"))
        self.assertEqual(CheckoutToken.objects.count(), 1)  # nothing made

    def test_it_holds_no_personal_data(self):
        _, order = self.order_of()
        ref = self.ref_of(order)
        waiting = self.ask(ref).content.decode()
        cache.delete(f"pack-verify:{order.pk}")
        self.pay(order)
        body = self.ask(ref).content.decode()
        order.refresh_from_db()
        for secret in (NAME, "Maria", MOBILE, "9171234567", EMAIL, order.public_id):
            self.assertNotIn(secret, waiting)
            self.assertNotIn(secret, body)
        for only_when_paid in (order.order_number, "148800"):
            self.assertNotIn(only_when_paid, waiting)
            self.assertIn(only_when_paid, body)

    def test_every_bad_reference_gives_the_one_expired_answer(self):
        _, order = self.order_of()
        ref = self.ref_of(order)
        calls = len(fake_xendit.calls)
        payload = {"o": order.public_id, "s": self.site.pk}
        bad = {
            "tampered": ref[:-1] + ("A" if ref[-1] != "A" else "B"),
            "junk": "nonsense",
            "non-ascii": "é:é:é",
            "very long": "a" * 5000,
            "other salt": signing.dumps(payload, salt="other"),
            "unknown order": signing.dumps({**payload, "o": "pko_missing"}, salt=return_ref.SALT),
            "other site payload": signing.dumps({**payload, "s": self.other_site.pk}, salt=return_ref.SALT),
            "not a dict": signing.dumps([1], salt=return_ref.SALT),
        }
        for label, value in bad.items():
            with self.subTest(label):
                self.assert_expired(self.ask(value))
                self.assert_expired(self.ask(value, recheck=True))
        self.assert_expired(self.ask(ref, host=OTHER_HOST))
        self.assertEqual(len(fake_xendit.calls), calls)

    def test_a_reference_older_than_seven_days_is_refused(self):
        _, order = self.order_of()
        ref = self.ref_of(order)
        now = timezone.now().timestamp()
        with mock.patch("django.core.signing.time.time", return_value=now + 7 * 86400 - 60):
            self.assertEqual(self.ask(ref).status_code, 200)
        with mock.patch("django.core.signing.time.time", return_value=now + 7 * 86400 + 60):
            self.assert_expired(self.ask(ref))

    def test_a_bank_transfer_order_is_not_answered_by_reference(self):
        token, body = self.placed()
        order = PackOrder.objects.get(order_number=body["order_number"])
        ref = return_ref.sign(order)
        self.assert_expired(self.ask(ref))
        self.assertEqual(self.ask(ref, token=token).json()["via"], "token")

    def test_the_reference_is_limited_per_ip_and_generously(self):
        self.assertGreaterEqual(C.RETURN_REF_IP_LIMIT[1] / C.RETURN_REF_IP_LIMIT[2] * 60, 20 * 10)
        token, order = self.order_of()
        ref = self.ref_of(order)
        with mock.patch.object(C, "RETURN_REF_IP_LIMIT", ("pack-return-ref-ip", 2, 60)):
            self.assertEqual(self.ask(ref).status_code, 200)
            self.assert_expired(self.ask("nonsense"))
            refused = self.ask(ref)
            self.assertEqual((refused.status_code, refused.json()["error"]["code"]), (429, "rate_limited"))
            self.assertEqual(self.ask(ref, ip="203.0.113.99").status_code, 200)
            self.assertEqual(self.ask(token=token).status_code, 200)  # the token path is not counted
            self.assertEqual(self.ask(ref, token=token).status_code, 200)  # nor a reference to its own order

    def test_it_is_never_logged(self):
        _, order = self.order_of()
        ref = self.ref_of(order)
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        with self.assertLogs("apps", level="DEBUG") as logs:
            logging.getLogger("apps").debug("start")
            self.pay_in_fake(order, amount=1000)  # a path that does write a log line
            self.ask(ref, recheck=True)
            self.ask(ref)
        for line in records + logs.output:
            self.assertNotIn(ref, line)
        stored = stored_in_cache()
        counted = f"throttle:{C.RETURN_REF_IP_LIMIT[0]}:{VISITOR}".encode()
        needle = ref.encode()
        self.assertFalse(any(needle in key for key in stored), "the reference is in a cache key")
        self.assertFalse(
            any(needle in value for values in stored.values() for value in values),
            "the reference is in a cached value",
        )
        self.assertTrue(any(key.endswith(counted) and stored[key] for key in stored), "the cache was not read")


class TokenAndReferenceTests(Case):
    def test_a_token_alone_is_as_before_plus_the_two_fields(self):
        token, order = self.order_of("sale_b")
        order.refresh_from_db()
        self.assert_answer(self.ask(token=token), {
            "payment_status": "waiting", "order_number": order.order_number, "pay_url": order.xendit_invoice_url,
            "package": "sale_b", "via": "token", "retry_ok": False, "paid": None, "funnel": "",
        })

    def test_a_token_with_no_order_answers_none(self):
        token = self.start()
        self.assert_answer(self.ask(token=token), {
            "payment_status": "none", "order_number": "", "pay_url": None, "package": "", "via": "token",
            "retry_ok": False, "paid": None, "funnel": "",
        })

    def test_the_same_order_is_answered_by_token_and_slides_it(self):
        token, order = self.order_of()
        soon = timezone.now() + timedelta(minutes=1)
        CheckoutToken.objects.filter(pk=self.token_row(token).pk).update(expires_at=soon)
        body = self.ask(self.ref_of(order), token=token).json()
        self.assertEqual((body["via"], body["order_number"]), ("token", order.order_number))
        self.assertGreater(self.token_row(token).expires_at, soon + timedelta(hours=1))

    def test_a_different_order_is_answered_by_the_reference_and_leaves_the_token_alone(self):
        token, _ = self.order_of()
        _, other = self.second_order()
        soon = timezone.now() + timedelta(minutes=1)
        CheckoutToken.objects.filter(pk=self.token_row(token).pk).update(expires_at=soon)
        self.assert_answer(self.ask(self.ref_of(other), token=token, retry=True), self.by_ref("waiting"))
        self.assertEqual(self.token_row(token).expires_at, soon)

    def test_an_unplaced_token_gives_way_to_a_reference(self):
        _, order = self.order_of()
        token = self.start(full_name="Juan Cruz", mobile="09181234567", email="juan@buyer.test")
        self.assert_answer(self.ask(self.ref_of(order), token=token), self.by_ref("waiting"))

    def test_a_bad_reference_with_a_live_token_is_the_token_alone(self):
        token, order = self.order_of()
        body = self.ask("nonsense", token=token).json()
        self.assertEqual((body["via"], body["order_number"]), ("token", order.order_number))


class FunnelTests(Case):
    """`funnel`: the order's own stored funnel, so "Try again" goes back to the right page."""

    def test_token_and_reference_carry_the_orders_stored_funnel_and_nothing_derived(self):
        token, order = self.order_of("sale_a")  # no funnel was said: package A does not make one up
        ref = self.ref_of(order)
        for stored in ("", "pack_page", "upgrade_sale"):
            PackOrder.objects.filter(pk=order.pk).update(funnel=stored)
            with self.subTest(stored=stored):
                by_token, by_reference = self.ask(token=token).json(), self.ask(ref).json()
                self.assertEqual((by_token["via"], by_reference["via"]), ("token", "ref"))
                self.assertEqual((by_token["funnel"], by_reference["funnel"]), (stored, stored))


class PaidBoxTests(Case):
    """`paid`: what the "Payment successful" page shows, only once the order is paid."""

    def test_token_and_reference_give_the_same_box_for_each_package(self):
        for index, package in enumerate(PACKAGES):
            with self.subTest(package=package):
                token, order = self.order_of(
                    package, full_name=f"Buyer {index}", mobile=f"0917000000{index}", email=f"b{index}@buyer.test")
                self.pay(order)
                order.refresh_from_db()
                expected = {
                    "package_name": NAMES[package], "amount_centavos": PRICE[package],
                    "order_number": order.order_number, "paid_at": order.paid_at.isoformat(),
                }
                by_token = self.ask(token=token).json()
                by_reference = self.ask(self.ref_of(order)).json()
                self.assertEqual((by_token["via"], by_reference["via"]), ("token", "ref"))
                self.assertEqual(by_token["paid"], expected)
                self.assertEqual(by_reference["paid"], expected)
                self.assertEqual(set(by_reference["paid"]), PAID_KEYS)
                self.assertIsNotNone(datetime.fromisoformat(expected["paid_at"]).utcoffset())
                self.assertEqual((by_reference["order_number"], by_reference["pay_url"]), ("", None))

    def test_every_state_but_paid_has_no_box(self):
        token, order = self.order_of()
        ref = self.ref_of(order)
        PackOrder.objects.filter(pk=order.pk).update(paid_at=timezone.now())  # a recorded time alone is not paid
        for status, _ in C.PAYMENT_STATUSES:
            if status == C.VERIFIED:
                continue
            with self.subTest(status=status):
                self.set_status(order, status)
                for response in (self.ask(token=token), self.ask(ref)):
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertIsNone(response.json()["paid"])
        with self.subTest("no_invoice"):
            PackOrder.objects.filter(pk=order.pk).update(
                payment_status=C.AWAITING_XENDIT, xendit_invoice_id="", xendit_invoice_url="")
            self.assertIsNone(self.ask(ref).json()["paid"])

    def test_no_recorded_paid_time_is_null_and_no_other_time_stands_in(self):
        token, order = self.order_of()
        self.pay(order)
        PackOrder.objects.filter(pk=order.pk).update(paid_at=None)
        order.refresh_from_db()
        self.assertIsNotNone(order.verified_at)
        for response in (self.ask(token=token), self.ask(self.ref_of(order))):
            self.assertIsNone(response.json()["paid"]["paid_at"])
            self.assertEqual(response.json()["paid"]["order_number"], order.order_number)

    def assert_box_without_time(self, token, order):
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)
        self.assertIsNotNone(order.paid_at)  # still stored, only not shown
        self.assertEqual(order.paid_at, order.verified_at)
        expected = {**self.box(order), "paid_at": None}
        for response in (self.ask(token=token), self.ask(self.ref_of(order))):
            self.assertEqual(response.json()["paid"], expected)

    def test_a_webhook_without_a_usable_paid_time_shows_none(self):
        for index, value in enumerate((None, "not-a-time", "2026-11-18T10:00:00")):  # the last has no time zone
            with self.subTest(value=value):
                token, order = self.order_of(mobile=f"0917000002{index}", email=f"w{index}@buyer.test")
                self.pay_in_fake(order)
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.webhook({**self.invoice_of(order), "paid_at": value})
                self.assertEqual(response.status_code, 200)
                self.assert_box_without_time(token, order)

    def test_a_status_read_without_a_usable_paid_time_shows_none(self):
        for index, value in enumerate((None, "not-a-time")):
            with self.subTest(value=value):
                token, order = self.order_of(mobile=f"0917000003{index}", email=f"r{index}@buyer.test")
                order.refresh_from_db()
                doc = {**self.pay_in_fake(order), "paid_at": value}
                with mock.patch.dict(fake_xendit._invoices, {order.xendit_invoice_id: doc}):
                    self.assertIsNone(self.ask(self.ref_of(order)).json()["paid"]["paid_at"])
                self.assert_box_without_time(token, order)

    def test_xendits_own_paid_time_is_shown_exactly(self):
        token, order = self.order_of()
        self.pay_in_fake(order)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.webhook({**self.invoice_of(order), "paid_at": "2026-11-18T10:00:00.123Z"})
        self.assertEqual(response.status_code, 200)
        for response in (self.ask(token=token), self.ask(self.ref_of(order))):
            self.assertEqual(response.json()["paid"]["paid_at"], "2026-11-18T10:00:00.123000+00:00")

    def test_an_unknown_package_code_uses_the_plain_name(self):
        _, order = self.order_of()
        order.payment_status, order.package = C.VERIFIED, "later"  # in memory: the database refuses the code
        self.assertEqual(api.paid_box(order)["package_name"], "Sante Membership Package")

    def held(self, **mismatch):
        """A real Xendit order held in xendit_mismatch: (token, order)."""
        token, order = self.order_of()
        if mismatch:  # a contact conflict, recorded as apply_state records one
            self.set_status(order, C.XENDIT_MISMATCH)
            order.add_event(C.EVENT_XENDIT_MISMATCH, new=mismatch)
        else:
            self.pay_in_fake(order, amount=1000)
            with self.captureOnCommitCallbacks(execute=True):
                self.webhook(order, paid_amount=1000)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.XENDIT_MISMATCH)
        return token, order

    def resolve(self, action, order, **fields):
        store = SimpleNamespace(pk=1, email="store@example.test")
        with self.captureOnCommitCallbacks(execute=True):
            action(store, self.site, order.public_id, state_version=order.state_version, reason="Checked with the buyer.",
                   **fields)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, C.VERIFIED)

    def assert_paid_with_no_box(self, token, order):
        for response in (self.ask(token=token), self.ask(self.ref_of(order))):
            body = response.json()
            self.assertEqual((response.status_code, body["payment_status"], body["paid"]), (200, "paid", None))

    def test_a_wrong_amount_the_store_accepted_is_paid_with_no_box(self):
        token, order = self.held()
        self.resolve(resolution.accept, order)
        self.assert_paid_with_no_box(token, order)

    def test_a_contact_conflict_the_store_fixed_is_paid_with_no_box(self):
        token, order = self.held(reason="contact_in_use", field="email")
        self.resolve(resolution.fix_contact, order, new_email="fixed@buyer.test")
        self.assert_paid_with_no_box(token, order)

    def test_checking_xendit_again_keeps_the_box_as_the_amount_matched(self):
        token, order = self.order_of()
        self.set_status(order, C.XENDIT_MISMATCH)
        order.add_event(C.EVENT_XENDIT_MISMATCH, new={"amount": "1000", "currency": "PHP"})
        self.pay_in_fake(order)  # Xendit now reports the right amount
        self.resolve(resolution.recheck, order)
        for response in (self.ask(token=token), self.ask(self.ref_of(order))):
            self.assertEqual(response.json()["paid"], self.box(order))

    def test_an_approved_bank_transfer_order_is_paid_with_no_box(self):
        token, body = self.placed()
        self.set_status(PackOrder.objects.get(order_number=body["order_number"]), C.VERIFIED)
        answer = self.ask(token=token).json()
        self.assertEqual((answer["payment_status"], answer["paid"]), ("paid", None))

    def test_a_paid_order_is_not_shown_to_a_bad_expired_or_other_sites_reference(self):
        _, order = self.order_of()
        self.pay(order)
        ref = self.ref_of(order)
        self.assert_expired(self.ask(ref[:-1] + ("A" if ref[-1] != "A" else "B")))
        self.assert_expired(self.ask(ref, host=OTHER_HOST))
        self.assert_expired(self.ask(signing.dumps({"o": order.public_id, "s": self.other_site.pk}, salt=return_ref.SALT)))
        later = timezone.now().timestamp() + 7 * 86400 + 60
        with mock.patch("django.core.signing.time.time", return_value=later):
            self.assert_expired(self.ask(ref))

    def test_an_order_that_turns_paid_during_the_calls_invoice_read_answers_with_the_box(self):
        for index, by_token in enumerate((True, False)):
            with self.subTest(by_token=by_token):
                token, order = self.order_of(mobile=f"0917000002{index}", email=f"r{index}@buyer.test")
                ref = self.ref_of(order)
                self.pay_in_fake(order)  # no webhook
                body = (self.ask(token=token) if by_token else self.ask(ref)).json()
                self.assertEqual(body["payment_status"], "paid")
                self.assertEqual(body["paid"], self.box(order))
                self.assertIsNotNone(body["paid"]["paid_at"])


class GrantsNothingTests(Case):
    @override_settings(META_EVENTS_ENABLED=True)
    def test_the_reference_opens_no_other_endpoint(self):
        _, order = self.order_of()
        self.pay(order)
        ref = self.ref_of(order)
        sessions_before, tokens_before = MemberSession.objects.count(), CheckoutToken.objects.count()
        self.assertEqual(self.ask(ref).status_code, 200)
        for path in ("onboarding/state", "onboarding/completed", "onboarding/address", "onboarding/details",
                     "onboarding/mobile/send", "checkout/state", "checkout/code/send", "member/pack",
                     "member/orders", "meta/purchase", "access/redeem"):
            for field in ({"token": ref}, {"order_ref": ref}, {"link": ref}):
                response = self.client.post(
                    f"/storefront/v1/{path}/", {"host": HOST, "visitor_ip": VISITOR, "consent": True, **field},
                    content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
                )
                self.assertGreaterEqual(response.status_code, 400, (path, field, response.content))
        self.assertEqual(
            (MemberSession.objects.count(), CheckoutToken.objects.count()), (sessions_before, tokens_before))


class RecheckTests(Case):
    def setUp(self):
        super().setUp()
        self.token, self.order = self.order_of("sale_a")
        self.ref = self.ref_of(self.order)

    def recheck(self, **kw):
        cache.delete(f"pack-recheck:{self.order.pk}")
        cache.delete(f"pack-verify:{self.order.pk}")
        return self.ask(self.ref, recheck=True, **kw)

    def expire_both(self):
        fake_xendit.expire(self.order.xendit_invoice_id)
        self.set_status(self.order, C.XENDIT_EXPIRED)

    def test_expired_at_xendit_is_confirmed_by_reference_and_by_token(self):
        fake_xendit.expire(self.order.xendit_invoice_id)
        self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a", retry_ok=True))
        self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a", retry_ok=True))  # already recorded
        cache.delete(f"pack-recheck:{self.order.pk}")
        body = self.ask(token=self.token, recheck=True).json()
        self.assertEqual((body["via"], body["payment_status"], body["retry_ok"]), ("token", "expired", True))

    def test_without_recheck_retry_ok_is_false_and_local_expiry_is_not_trusted(self):
        self.set_status(self.order, C.XENDIT_EXPIRED)  # as expire_overdue does: no Xendit read
        self.assert_answer(self.ask(self.ref), self.by_ref("expired", "sale_a"))
        self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a"))  # Xendit still says PENDING

    def test_a_late_paid_webhook_before_the_recheck(self):
        self.set_status(self.order, C.XENDIT_EXPIRED)
        self.pay(self.order)
        self.assert_answer(self.recheck(), self.by_ref("paid", "sale_a", order=self.order))

    def test_paid_found_by_the_recheck_itself_is_applied(self):
        self.set_status(self.order, C.XENDIT_EXPIRED)
        self.pay_in_fake(self.order)
        self.assert_answer(self.recheck(), self.by_ref("paid", "sale_a", order=self.order))
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, C.VERIFIED)

    def test_unreachable_unreadable_or_key_refused_confirms_nothing(self):
        self.expire_both()
        for key in ("xnd_down", "xnd_rejected"):
            with self.subTest(key):
                give_key(self.site, api_key=key)
                self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a"))
        give_key(self.site)
        for doc in ([], {"status": "EXPIRED"}, "nonsense"):
            with self.subTest(doc=doc), mock.patch.object(xendit_client, "get_invoice", return_value=doc):
                self.assertFalse(self.recheck().json()["retry_ok"])
        with mock.patch.object(reconcile, "read_invoice_status", side_effect=RuntimeError):
            self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a"))

    def test_a_throttled_recheck_is_not_a_confirmation(self):
        self.expire_both()
        self.assertTrue(self.recheck().json()["retry_ok"])
        calls = len(fake_xendit.calls)
        self.assertFalse(self.ask(self.ref, recheck=True).json()["retry_ok"])
        self.assertEqual(len(fake_xendit.calls), calls)

    def test_the_page_polling_does_not_use_up_the_recheck(self):
        self.ask(self.ref)  # read_once
        fake_xendit.expire(self.order.xendit_invoice_id)
        self.assertTrue(self.ask(self.ref, recheck=True).json()["retry_ok"])

    def test_pending_mismatch_paid_and_bank_are_never_retryable(self):
        self.assert_answer(self.recheck(), self.by_ref("waiting", "sale_a"))
        self.expire_both()
        for status, word in ((C.XENDIT_MISMATCH, "mismatch"), (C.XENDIT_CLOSED, "not_accepted"), (C.VERIFIED, "paid")):
            self.set_status(self.order, status)
            paid = self.order if status == C.VERIFIED else None
            self.assert_answer(self.recheck(), self.by_ref(word, "sale_a", order=paid))

    def never_invoiced(self, status):
        fake_xendit.reset()
        PackOrder.objects.filter(pk=self.order.pk).update(
            payment_status=status, xendit_invoice_id="", xendit_invoice_url="")

    def test_never_invoiced_and_none_at_xendit(self):
        # awaiting_xendit is not gone: `retry` with the old token can still create an invoice
        for status, word, gone in (
                (C.XENDIT_EXPIRED, "expired", True), (C.AWAITING_XENDIT, "no_invoice", False)):
            with self.subTest(status=status):
                self.never_invoiced(status)
                self.assert_answer(self.recheck(), self.by_ref(word, "sale_a", retry_ok=gone))
                self.assertEqual(fake_xendit.calls[-1], ("GET", "/v2/invoices"))

    def test_never_invoiced_but_lookup_fails_or_an_invoice_is_being_made(self):
        self.never_invoiced(C.XENDIT_EXPIRED)
        give_key(self.site, api_key="xnd_down")
        self.assertFalse(self.recheck().json()["retry_ok"])
        give_key(self.site)
        with mock.patch.object(xendit_client, "_call", return_value={"odd": 1}):
            self.assertFalse(self.recheck().json()["retry_ok"])
        cache.add(f"pack-invoice-claim:{self.order.pk}", 1, 60)
        self.assertFalse(self.recheck().json()["retry_ok"])

    def lost_invoice(self):
        """Xendit has an invoice this order never stored (a create that timed out)."""
        doc = fake_xendit.get(self.order.xendit_invoice_id)
        PackOrder.objects.filter(pk=self.order.pk).update(xendit_invoice_id="", xendit_invoice_url="")
        return doc

    def test_a_lost_invoice_pending_paid_or_expired(self):
        doc = self.lost_invoice()
        self.assertFalse(self.recheck().json()["retry_ok"])
        doc["status"] = "EXPIRED"
        self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a", retry_ok=True))
        doc.update(status="PAID", paid_amount=doc["amount"], paid_at="2026-11-18T10:00:00.000Z")
        self.assert_answer(self.recheck(), self.by_ref("paid", "sale_a", order=self.order))

    def sibling(self, status):
        """A second invoice of the same reference (a create that timed out, then a retry); the stored one
        has expired."""
        self.order.refresh_from_db()
        doc = dict(fake_xendit.get(self.order.xendit_invoice_id), id="fake-sibling", status=status)
        if status == "PAID":
            doc.update(paid_amount=doc["amount"], paid_at="2026-11-18T10:00:00.000Z")
        fake_xendit._invoices["fake-sibling"] = doc
        fake_xendit.expire(self.order.xendit_invoice_id)

    def test_a_payable_sibling_is_never_gone(self):
        self.sibling("PENDING")
        self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a"))
        self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a"))  # already recorded

    def test_a_paid_sibling_is_applied_and_never_gone(self):
        self.sibling("PAID")
        self.assert_answer(self.recheck(), self.by_ref("paid", "sale_a", order=self.order))
        self.order.refresh_from_db()
        self.assertEqual((self.order.payment_status, self.order.xendit_invoice_id), (C.VERIFIED, "fake-sibling"))

    def test_expired_but_the_lookup_by_reference_fails_is_never_gone(self):
        self.expire_both()
        for answer in ({"side_effect": xendit_client.XenditError("unavailable")}, {"return_value": []},
                       {"side_effect": RuntimeError}):
            with self.subTest(answer=answer), mock.patch.object(xendit_client, "find_invoices", **answer):
                self.assert_answer(self.recheck(), self.by_ref("expired", "sale_a"))

    def test_the_lookup_by_reference_runs_only_when_the_stored_invoice_reads_expired(self):
        with mock.patch.object(reconcile, "find_invoice_status") as lookup:
            self.assertFalse(self.recheck().json()["retry_ok"])  # still PENDING
            self.pay_in_fake(self.order)
            self.assertFalse(self.recheck().json()["retry_ok"])
        lookup.assert_not_called()


class AfterRetryOkTests(Case):
    """Money that turns up on the old order after retry_ok allowed a new one stays in view."""

    def old_and_new(self):
        token, old = self.order_of("sale_a")
        ref = self.ref_of(old)
        fake_xendit.expire(old.xendit_invoice_id)
        self.assertTrue(self.ask(ref, recheck=True).json()["retry_ok"])
        _, new = self.order_of("sale_a")  # the same buyer buys again
        return old, new

    def late_paid(self, order):
        fake_xendit.get(order.xendit_invoice_id)["status"] = "PENDING"
        self.pay(order)
        order.refresh_from_db()

    def problems(self):
        return [card for card in resolution.list_problems(self.site)["cards"]]

    def test_old_paid_late_before_the_new_one(self):
        old, new = self.old_and_new()
        self.late_paid(old)
        self.assertEqual(old.payment_status, C.VERIFIED)
        self.pay(new)
        new.refresh_from_db()
        self.assertEqual(new.payment_status, C.XENDIT_MISMATCH)  # held for the Subscriber
        self.assertEqual(len(self.problems()), 1)

    def test_new_paid_first_then_old_paid_late(self):
        old, new = self.old_and_new()
        self.pay(new)
        self.late_paid(old)
        self.assertEqual(old.payment_status, C.XENDIT_MISMATCH)
        self.assertEqual(len(self.problems()), 1)


class AffiliateAfterRetryOkTests(AffiliateCase):
    def test_the_superseded_path_keeps_the_late_payment_listed(self):
        _, raw = self.affiliate()
        orders = []
        for _ in range(2):
            token = self.start_bound(raw)
            with self.captureOnCommitCallbacks(execute=True):
                number = self.place_xendit(token, member_token=raw).json()["order_number"]
            order = PackOrder.objects.get(order_number=number)
            if not orders:
                fake_xendit.expire(order.xendit_invoice_id)
                body = self.post("payment-status/", token=token, recheck=True).json()
                self.assertTrue(body["retry_ok"])
            orders.append(order)
        old = orders[0]
        fake_xendit.get(old.xendit_invoice_id)["status"] = "PENDING"
        self.pay_in_fake(old)
        with self.captureOnCommitCallbacks(execute=True):
            self.webhook(old)
        old.refresh_from_db()
        self.assertEqual(old.payment_status, C.XENDIT_EXPIRED)
        self.assertEqual(old.events.filter(kind=C.EVENT_XENDIT_SUPERSEDED).count(), 1)
        self.assertEqual(len(resolution.list_problems(self.site)["cards"]), 1)
