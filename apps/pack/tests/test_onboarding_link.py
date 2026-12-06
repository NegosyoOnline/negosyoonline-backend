"""The store owner's "Email onboarding link" (ClickUp z8uq9mqc4b): POST .../pack/orders/{id}/onboarding-link/."""
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import override_settings

from apps.members.models import Member
from apps.pack import access, checkout, constants as C, notices
from apps.pack.models import CheckoutToken, PackOrder, PackOrderEvent, SanteRegistration
from apps.pack.tests.owner_base import OwnerTestCase, make_order
from apps.storefront.tests.base import SECRET


def unfinished_order(site, **kw):
    """A verified order whose buyer has not finished onboarding: no address, mobile still unconfirmed."""
    order, _ = make_order(site, status=C.VERIFIED, address=False, **kw)
    Member.objects.filter(pk=order.member_id).update(mobile_state="pending", email_state="pending", source="onboarding")
    order.refresh_from_db()
    return order


class OnboardingLinkTests(OwnerTestCase):
    def email_link(self, order, site_id=None):
        return self.post(self.url(f"{order.public_id}/onboarding-link/", site_id=site_id), {})

    def link_mails(self):
        return [m for m in mail.outbox if "secure link" in m.subject]

    def test_sends_to_the_members_current_email_and_audits(self):
        order = unfinished_order(self.site)
        res = self.email_link(order)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json(), {"sent": True, "sent_to": order.member.email})
        mails = self.link_mails()
        self.assertEqual(len(mails), 1)
        self.assertEqual(mails[0].to, [order.member.email])
        self.assertIn("/funnel/membership-pack/access/", mails[0].body)
        event = PackOrderEvent.objects.get(order=order, kind=C.EVENT_ONBOARDING_LINK_SENT)
        self.assertEqual((event.actor_type, event.actor_ref, event.actor_label),
                         ("subscriber", self.account.pk, self.account.email))
        self.assertNotIn(order.member.email, str(event.new))

    def test_uses_the_updated_email(self):
        order = unfinished_order(self.site)
        Member.objects.filter(pk=order.member_id).update(email="fixed@buyer.test")
        self.assertEqual(self.email_link(order).json()["sent_to"], "fixed@buyer.test")
        self.assertEqual(self.link_mails()[0].to, ["fixed@buyer.test"])

    def test_detail_flag(self):
        order = unfinished_order(self.site)
        flag = self.get(self.url(f"{order.public_id}/")).json()["onboarding_link"]
        self.assertTrue(flag["available"])

    def test_not_paid_is_refused_and_flag_hidden(self):
        order = unfinished_order(self.site)
        PackOrder.objects.filter(pk=order.pk).update(payment_status=C.PENDING_REVIEW)
        self.assertEqual(self.email_link(order).status_code, 409)
        self.assertEqual(self.email_link(order).json()["error"]["code"], "not_paid")
        self.assertFalse(self.get(self.url(f"{order.public_id}/")).json()["onboarding_link"]["available"])
        self.assertEqual(self.link_mails(), [])

    def test_complete_onboarding_is_refused(self):
        order, _ = make_order(self.site, status=C.VERIFIED)  # address on file, contacts verified
        SanteRegistration.objects.create(site=self.site, member=order.member, pack_order=order, status="registered")
        res = self.email_link(order)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "complete"))
        self.assertFalse(self.get(self.url(f"{order.public_id}/")).json()["onboarding_link"]["available"])

    def test_confirmed_mobile_is_refused_with_a_clear_message(self):
        order = unfinished_order(self.site)
        Member.objects.filter(pk=order.member_id).update(mobile_state="verified")
        res = self.email_link(order)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (409, "mobile_confirmed"))
        self.assertEqual(self.link_mails(), [])

    def test_no_email_is_refused(self):
        order = unfinished_order(self.site)
        Member.objects.filter(pk=order.member_id).update(email="")
        self.assertEqual(self.email_link(order).json()["error"]["code"], "no_email")

    def test_other_site_and_unknown_order_are_404(self):
        ben, site, other, _ = self.other_site()
        order = unfinished_order(site)
        self.assertEqual(self.email_link(order).status_code, 404)  # Ben's order through Ana's site
        self.assertEqual(self.post(self.url(f"{order.public_id}/onboarding-link/", site_id=site.public_id), {}).status_code, 404)
        self.assertEqual(self.post(self.url("pko_missing/onboarding-link/"), {}).status_code, 404)
        self.assertEqual(self.link_mails(), [])

    def test_signed_out_is_refused(self):
        order = unfinished_order(self.site)
        res = self.client_class().post(self.url(f"{order.public_id}/onboarding-link/"), {}, content_type="application/json", secure=True)
        self.assertIn(res.status_code, (401, 403))

    def test_owner_limit_is_three_an_hour_per_order_and_leaves_the_buyers_budget(self):
        order = unfinished_order(self.site)
        for _ in range(3):
            self.assertEqual(self.email_link(order).status_code, 200)
        res = self.email_link(order)
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (429, "rate_limited"))
        self.assertIn("3 times", res.json()["error"]["message"])
        self.assertEqual(len(self.link_mails()), 3)
        self.assertTrue(access.open_link(order.member))  # the buyer's own renew budget was not spent
        cache.clear()
        self.assertEqual(self.email_link(order).status_code, 200)

    def test_resending_replaces_the_open_link(self):
        order = unfinished_order(self.site)
        self.email_link(order)
        first = access.open_link(order.member)
        self.email_link(order)
        second = access.open_link(order.member)
        self.assertNotEqual(first.pk, second.pk)
        first.refresh_from_db()
        self.assertFalse(access.is_open(first))


@override_settings(STOREFRONT_ENABLED=True, STOREFRONT_SERVER_SECRET=SECRET)
class RedeemResumesPaidOrderTests(OwnerTestCase):
    def test_the_emailed_link_resumes_this_paid_order(self):
        """One order per member (PackOrder.member is one-to-one), so a redeemed link can only open this order."""
        order = unfinished_order(self.site)
        self.assertEqual(self.post(self.url(f"{order.public_id}/onboarding-link/"), {}).status_code, 200)
        row = access.open_link(order.member)
        with mock.patch("apps.pack.api._site", return_value=self.site):
            res = self.client.post(
                "/storefront/v1/access/redeem/", {"host": notices.host_for(self.site), "link": access.signed_id(row)},
                content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}",
                HTTP_X_REAL_IP="198.51.100.200",
            ).json()
        self.assertTrue(res["redeemed"])
        token = CheckoutToken.objects.get(site=self.site, token_hash=checkout.token_hash(res["token"]))
        self.assertEqual(token.order_ref, order.pk)
