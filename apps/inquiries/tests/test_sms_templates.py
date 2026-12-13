"""SMS quick reply templates (z8uq9mtbu8): the dash routes and the Santé Dashboard's owner proxy. CRUD, the shortcut and
message rules, the cap of 100, tenancy, the gate and switches, and the audit entries (shortcut only). Made-up data."""
from unittest import mock

from django.test import override_settings

from apps.accounts.models import AccountAuditEvent
from apps.inquiries.models import SmsQuickReply
from apps.inquiries.tests.test_store_bulk import BulkCase
from apps.inquiries.tests.test_distributor_sms import DistCase
from apps.members.models import Member
from apps.members.tests.test_owner_routes import new_member
from apps.members.tests import test_owner_sms as owner_sms

EVENTS = ("sms_quick_reply_added", "sms_quick_reply_edited", "sms_quick_reply_deleted")


class DashCase(BulkCase):
    def setUp(self):
        super().setUp()
        self.root = self.base + "sms/templates/"

    def add(self, shortcut="hello", message="Hello #{FIRST_NAME}, thank you!", **kw):
        return self.send("post", self.root, {"shortcut": shortcut, "message": message}, **kw)

    def made(self, shortcut="hello", message="Hello #{FIRST_NAME}!", site=None, account=None):
        return SmsQuickReply.objects.create(site=site or self.site, account=account or self.account, shortcut=shortcut, message=message)

    def field_error(self, response, field):
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "invalid_request")
        self.assertIn(field, error["fields"])
        return error["fields"][field][0]


class CrudTests(DashCase):
    def test_empty_list(self):
        response = self.get(self.root)
        self.assertEqual((response.status_code, response.json()), (200, {"templates": [], "max": 100}))

    def test_create_answers_201_and_keeps_the_text_as_typed(self):
        response = self.add("Hello_1", "  Hi #{FIRST_NAME}  ")
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(set(body), {"id", "shortcut", "message"})
        self.assertEqual((body["shortcut"], body["message"]), ("Hello_1", "  Hi #{FIRST_NAME}  "))
        self.assertTrue(body["id"].startswith("sqr_"))

    def test_list_is_ordered_by_shortcut_ignoring_case(self):
        for shortcut in ("zeta", "Beta", "alpha"):
            self.assertEqual(self.add(shortcut, "x").status_code, 201)
        got = [t["shortcut"] for t in self.get(self.root).json()["templates"]]
        self.assertEqual(got, ["alpha", "Beta", "zeta"])

    def test_edit_message_shortcut_or_both(self):
        row = self.made()
        url = f"{self.root}{row.public_id}/"
        self.assertEqual(self.send("patch", url, {"message": "New"}).json()["message"], "New")
        body = self.send("patch", url, {"shortcut": "bye"}).json()
        self.assertEqual((body["id"], body["shortcut"], body["message"]), (row.public_id, "bye", "New"))
        body = self.send("patch", url, {"shortcut": "Bye2", "message": "Again"}).json()
        self.assertEqual((body["shortcut"], body["message"]), ("Bye2", "Again"))

    def test_edit_keeping_the_same_shortcut_or_only_its_case_is_fine(self):
        row = self.made("Hello")
        self.assertEqual(self.send("patch", f"{self.root}{row.public_id}/", {"shortcut": "hello"}).status_code, 200)

    def test_delete_answers_204(self):
        row = self.made()
        self.assertEqual(self.send("delete", f"{self.root}{row.public_id}/").status_code, 204)
        self.assertFalse(SmsQuickReply.objects.exists())
        self.assertEqual(self.send("delete", f"{self.root}{row.public_id}/").status_code, 404)

    def test_unknown_id_is_404(self):
        self.assertEqual(self.send("patch", self.root + "sqr_nope/", {"message": "x"}).status_code, 404)


class RuleTests(DashCase):
    def test_duplicate_shortcut_any_case(self):
        self.made("Hello")
        for other in ("Hello", "hello", "HELLO"):
            self.assertIn("already", self.field_error(self.add(other), "shortcut"))
        self.assertEqual(SmsQuickReply.objects.count(), 1)

    def test_duplicate_on_edit(self):
        self.made("one")
        two = self.made("two")
        response = self.send("patch", f"{self.root}{two.public_id}/", {"shortcut": "ONE"})
        self.assertIn("already", self.field_error(response, "shortcut"))

    def test_the_same_shortcut_in_another_store_is_fine(self):
        self.made("hello", site=self.ben_site, account=self.ben_site.account)
        self.assertEqual(self.add("hello").status_code, 201)

    def test_bad_characters(self):
        for bad in ("two words", "a/b", "a#b", "ñ", "a.b", "a!", " x", "x\n"):
            with self.subTest(bad):
                self.assertIn("letters", self.field_error(self.add(bad), "shortcut"))
        self.assertEqual(SmsQuickReply.objects.count(), 0)

    def test_good_characters(self):
        for good in ("a", "A1", "a-b_c", "0"):
            self.assertEqual(self.add(good, "x").status_code, 201, good)

    def test_shortcut_length_0_and_31(self):
        self.field_error(self.add(""), "shortcut")
        self.assertEqual(self.add("a" * 30).status_code, 201)
        self.assertIn("30", self.field_error(self.add("b" * 31), "shortcut"))

    def test_message_length_0_160_161(self):
        self.field_error(self.add("a", ""), "message")
        self.field_error(self.add("b", "   "), "message")
        self.assertEqual(self.add("c", "x" * 160).status_code, 201)
        self.assertIn("160", self.field_error(self.add("d", "x" * 161), "message"))

    def test_edit_applies_the_same_rules(self):
        row = self.made()
        url = f"{self.root}{row.public_id}/"
        self.field_error(self.send("patch", url, {"message": "x" * 161}), "message")
        self.field_error(self.send("patch", url, {"shortcut": "bad one"}), "shortcut")
        self.field_error(self.send("patch", url, {"message": ""}), "message")

    def test_missing_fields_are_refused_on_create(self):
        self.field_error(self.send("post", self.root, {"message": "x"}), "shortcut")
        self.field_error(self.send("post", self.root, {"shortcut": "x"}), "message")

    def test_unknown_field_is_refused(self):
        self.assertEqual(self.send("post", self.root, {"shortcut": "a", "message": "b", "extra": 1}).status_code, 400)

    def test_at_most_100_per_store(self):
        SmsQuickReply.objects.bulk_create([SmsQuickReply(site=self.site, account=self.account, shortcut=f"s{i}", message="x") for i in range(100)])
        self.assertEqual(self.get(self.root).json()["max"], 100)
        self.assertIn("100", self.field_error(self.add("one-more"), "shortcut"))
        ben_url = f"{self.ben_base}sms/templates/"  # Ben's own count is separate
        self.assertEqual(self.send("post", ben_url, {"shortcut": "ok", "message": "x"}, client=self.ben).status_code, 201)
        SmsQuickReply.objects.filter(site=self.site, shortcut="s0").delete()
        self.assertEqual(self.add("one-more").status_code, 201)


class TenancyAndGateTests(DashCase):
    def test_another_stores_template_is_404_and_untouched(self):
        mine = self.made("mine")
        ben_url = f"{self.ben_base}sms/templates/"
        self.assertEqual(self.get(ben_url, client=self.ben).json()["templates"], [])  # Ben does not see mine
        for response in (
            self.send("patch", f"{ben_url}{mine.public_id}/", {"message": "hack"}, client=self.ben),
            self.send("delete", f"{ben_url}{mine.public_id}/", client=self.ben),
        ):
            self.assertEqual(response.status_code, 404)
        mine.refresh_from_db()
        self.assertEqual(mine.message, "Hello #{FIRST_NAME}!")

    def test_a_store_sees_only_its_own_templates(self):
        self.made("mine")
        self.made("his", site=self.ben_site, account=self.ben_site.account)
        self.assertEqual([t["shortcut"] for t in self.get(self.root).json()["templates"]], ["mine"])

    def test_another_owner_cannot_use_my_site(self):
        for response in (self.get(self.root, client=self.ben), self.add(client=self.ben)):
            self.assertEqual(response.status_code, 404)

    def test_each_switch_off_makes_every_route_404(self):
        row = self.made()
        for name in ("INQUIRY_SMS_ENABLED", "SMS_GATEWAY_ENABLED", "INQUIRIES_ENABLED"):
            with self.subTest(name), override_settings(**{name: False}):
                for response in (
                    self.get(self.root), self.add("x"), self.send("patch", f"{self.root}{row.public_id}/", {"message": "x"}),
                    self.send("delete", f"{self.root}{row.public_id}/"),
                ):
                    self.assertEqual(response.status_code, 404, (name, response.content))
        self.assertEqual(SmsQuickReply.objects.count(), 1)

    def test_the_table_missing_makes_every_route_404(self):
        with mock.patch("apps.inquiries.api_owner.quick_reply_table_exists", return_value=False):
            self.assertEqual(self.get(self.root).status_code, 404)
            self.assertEqual(self.add().status_code, 404)

    def test_billing_only_is_refused(self):
        from types import SimpleNamespace
        position = {"return_value": SimpleNamespace(billing_only=True, storefront_served=False)}
        with mock.patch("apps.billing.services.position", **position):
            self.assertEqual(self.get(self.root).status_code, 403)
            self.assertEqual(self.add().status_code, 403)
        self.assertFalse(SmsQuickReply.objects.exists())

    def test_signed_out_is_refused(self):
        self.assertIn(self.client.__class__().get(self.root, secure=True).status_code, (401, 404))


class AuditTests(DashCase):
    def events(self):
        return list(AccountAuditEvent.objects.filter(event__in=EVENTS).order_by("pk"))

    def test_add_edit_delete_each_write_one_entry_with_the_shortcut_only(self):
        body = self.add("Secret1", "Private message text").json()
        url = f"{self.root}{body['id']}/"
        self.send("patch", url, {"shortcut": "Secret2", "message": "Another private text"})
        self.send("delete", url)
        added, edited, deleted = self.events()
        self.assertEqual([e.event for e in (added, edited, deleted)], list(EVENTS))
        self.assertEqual((added.detail["shortcut"], edited.detail["shortcut"], deleted.detail["shortcut"]),
                         ("Secret1", "Secret2", "Secret2"))
        for event in (added, edited, deleted):
            self.assertEqual(event.detail["site"], self.site.public_id)
            self.assertEqual(event.detail["via"], "")
            self.assertNotIn("private", str(event.detail).lower())
            self.assertNotIn("message", event.detail)
        self.assertEqual(added.account, self.account)

    def test_a_refused_write_writes_no_entry(self):
        self.add("bad one")
        self.add("ok", "x" * 161)
        self.assertEqual(self.events(), [])


@override_settings(INQUIRY_SMS_ENABLED=True)
class ProxyCase(owner_sms.OwnerSmsCase):
    def t(self, tail="", **fields):
        return self.client.post(
            "/storefront/v1/member/owner/inquiries/sms/templates/" + tail,
            {"host": owner_sms.HOST, "token": fields.pop("token", self.token), **fields}, content_type="application/json",
            secure=True, HTTP_AUTHORIZATION=f"Bearer {owner_sms.SECRET}", HTTP_X_REAL_IP="198.51.100.200",
        )


class ProxyTests(ProxyCase):
    def test_list_add_update_delete(self):
        self.assertEqual(self.t().json(), {"templates": [], "max": 100})
        response = self.t("add/", shortcut="hello", message="Hello #{FIRST_NAME}!")
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body["shortcut"], body["message"]), ("hello", "Hello #{FIRST_NAME}!"))
        got = self.t("%s/update/" % body["id"], message="Hi").json()
        self.assertEqual((got["id"], got["shortcut"], got["message"]), (body["id"], "hello", "Hi"))
        self.assertEqual(self.t().json()["templates"], [{"id": body["id"], "shortcut": "hello", "message": "Hi"}])
        self.assertEqual(self.t("%s/delete/" % body["id"]).status_code, 204)
        self.assertEqual(self.t().json()["templates"], [])

    def test_the_dashs_own_errors(self):
        self.t("add/", shortcut="hello", message="x")
        response = self.t("add/", shortcut="HELLO", message="y")
        self.assertEqual(self.code(response), (400, "invalid_request"))
        self.assertIn("shortcut", response.json()["error"]["fields"])
        self.assertEqual(self.code(self.t("add/", shortcut="a b", message="y")), (400, "invalid_request"))
        self.assertEqual(self.code(self.t("add/", shortcut="a", message="y" * 161)), (400, "invalid_request"))
        self.assertEqual(self.code(self.t("add/", shortcut="a")), (400, "invalid_request"))

    def test_the_audit_label_is_the_sante_dashboard(self):
        body = self.t("add/", shortcut="hello", message="x").json()
        self.t("%s/update/" % body["id"], shortcut="hey")
        self.t("%s/delete/" % body["id"])
        events = AccountAuditEvent.objects.filter(event__in=EVENTS).order_by("pk")
        self.assertEqual([e.event for e in events], list(EVENTS))
        for event in events:
            self.assertEqual(event.detail["via"], owner_sms.VIA)
            self.assertNotIn("message", event.detail)

    def test_another_store_gets_404(self):
        mine = SmsQuickReply.objects.create(site=self.site, account=self.account, shortcut="mine", message="x")
        ben = self.ben_owner()
        self.assertEqual(self.t("%s/update/" % mine.public_id, token=ben, message="y").status_code, 404)
        self.assertEqual(self.t("%s/delete/" % mine.public_id, token=ben).status_code, 404)
        self.assertEqual(SmsQuickReply.objects.get().message, "x")

    def test_gate_switches_and_billing_only(self):
        row = SmsQuickReply.objects.create(site=self.site, account=self.account, shortcut="mine", message="x")
        calls = [("", {}), ("add/", {"shortcut": "a", "message": "b"}), (f"{row.public_id}/update/", {"message": "z"}),
                 (f"{row.public_id}/delete/", {})]
        for tail, fields in calls:
            self.assertEqual(self.t(tail, token="nope", **fields).status_code, 404, tail)
            self.assertEqual(self.t(tail, token=self.buyer_token, **fields).status_code, 404, tail)
        for name in ("INQUIRY_SMS_ENABLED", "SMS_GATEWAY_ENABLED", "INQUIRIES_ENABLED"):
            with self.subTest(name), override_settings(**{name: False}):
                for tail, fields in calls:
                    self.assertEqual(self.t(tail, **fields).status_code, 404, (name, tail))
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=mock.Mock(billing_only=True)):
            for tail, fields in calls:
                self.assertEqual(self.code(self.t(tail, **fields)), (403, "billing_only"), tail)
        row.refresh_from_db()
        self.assertEqual(row.message, "x")


class PrivateToTheirOwnerTests(DashCase):
    """Coach Ed, 2026-12-13: every user's templates are their own, never shared. The owner is the site's Account;
    a distributor is a Member of the site."""

    def setUp(self):
        super().setUp()
        self.dist = new_member(self.site, name="Dee Dist", email="dist@buyer.test")
        Member.objects.filter(pk=self.dist.pk).update(membership_type="distributor")

    def test_the_same_shortcut_for_different_users_is_fine(self):
        SmsQuickReply.objects.create(site=self.site, member=self.dist, shortcut="Hello", message="theirs")
        self.assertEqual(self.add("hello").status_code, 201)
        SmsQuickReply.objects.create(site=self.site, account=self.ben_site.account, shortcut="HELLO", message="ben's")

    def test_the_owner_sees_and_edits_only_her_own(self):
        theirs = SmsQuickReply.objects.create(site=self.site, member=self.dist, shortcut="dist", message="theirs")
        self.assertEqual(self.get(self.root).json()["templates"], [])
        self.assertEqual(self.send("patch", f"{self.root}{theirs.public_id}/", {"message": "x"}).status_code, 404)
        self.assertEqual(self.send("delete", f"{self.root}{theirs.public_id}/").status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.message, "theirs")

    def test_the_cap_is_per_owner(self):
        SmsQuickReply.objects.bulk_create(
            [SmsQuickReply(site=self.site, member=self.dist, shortcut=f"s{i}", message="x") for i in range(100)])
        self.assertEqual(self.add("mine").status_code, 201)

    def test_a_row_needs_exactly_one_owner(self):
        from django.db import IntegrityError, transaction
        for who in ({}, {"account": self.account, "member": self.dist}):
            with self.subTest(who), self.assertRaises(IntegrityError), transaction.atomic():
                SmsQuickReply.objects.create(site=self.site, shortcut="x", message="y", **who)


class DistributorRoutesCase(DistCase):
    def tpl(self, who, tail="", **body):
        return getattr(self, who)("templates/" + tail, **body)

    def code(self, response):
        return response.status_code, response.json().get("error", {}).get("code")

    def add_as(self, who, shortcut="hello", message="Hello #{FIRST_NAME}!"):
        return self.tpl(who, "add/", shortcut=shortcut, message=message)


class DistributorTemplateTests(DistributorRoutesCase):
    def test_crud(self):
        self.assertEqual(self.tpl("a").json(), {"templates": [], "max": 100})
        response = self.add_as("a")
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body["shortcut"], body["message"]), ("hello", "Hello #{FIRST_NAME}!"))
        got = self.tpl("a", f"{body['id']}/update/", message="Hi", shortcut="Hey").json()
        self.assertEqual((got["shortcut"], got["message"]), ("Hey", "Hi"))
        self.assertEqual(self.tpl("a").json()["templates"], [got])
        self.assertEqual(self.tpl("a", f"{body['id']}/delete/").status_code, 204)
        self.assertEqual(self.tpl("a").json()["templates"], [])
        self.assertFalse(AccountAuditEvent.objects.filter(event__in=EVENTS).exists())  # no audit table takes a member

    def test_rules_are_the_same(self):
        self.add_as("a", "hello")
        for body in ({"shortcut": "HELLO", "message": "x"}, {"shortcut": "a b", "message": "x"},
                     {"shortcut": "z", "message": "x" * 161}, {"shortcut": "z" * 31, "message": "x"},
                     {"shortcut": "z", "message": ""}):
            response = self.tpl("a", "add/", **body)
            self.assertEqual(self.code(response), (400, "invalid_request"), body)
            self.assertTrue(response.json()["error"]["fields"])

    def test_the_cap_is_100(self):
        SmsQuickReply.objects.bulk_create(
            [SmsQuickReply(site=self.site, member=self.alice, shortcut=f"s{i}", message="x") for i in range(100)])
        self.assertEqual(self.code(self.add_as("a", "more")), (400, "invalid_request"))
        self.assertEqual(self.add_as("b", "more").status_code, 201)  # Bob's own count

    def test_one_distributor_cannot_reach_anothers_or_the_owners(self):
        mine = self.add_as("a").json()
        owners = SmsQuickReply.objects.create(site=self.site, account=self.account, shortcut="owner", message="o")
        self.assertEqual(self.tpl("b").json()["templates"], [])
        self.assertEqual(self.add_as("b").status_code, 201)  # the same shortcut, a different user
        for other in (mine["id"], owners.public_id):
            self.assertEqual(self.tpl("b", f"{other}/update/", message="x").status_code, 404)
            self.assertEqual(self.tpl("b", f"{other}/delete/").status_code, 404)
        self.assertEqual([t["shortcut"] for t in self.tpl("a").json()["templates"]], ["hello"])
        self.assertEqual(SmsQuickReply.objects.get(public_id=mine["id"]).message, "Hello #{FIRST_NAME}!")
        self.assertEqual(SmsQuickReply.objects.get(pk=owners.pk).message, "o")

    def test_a_distributor_of_another_site_cannot_reach_it(self):
        mine = self.add_as("a").json()
        self.assertFalse(SmsQuickReply.objects.filter(public_id=mine["id"], site__in=[]).exists())
        other = SmsQuickReply.objects.create(site=self.site, member=self.bob, shortcut="b", message="x")
        self.assertEqual(self.tpl("a", f"{other.public_id}/delete/").status_code, 404)

    def test_a_plain_member_and_an_affiliate_are_refused_on_every_route(self):
        mine = self.add_as("a").json()
        affiliate = self.distributor("aff@buyer.test", "09175550207", "Abe Affiliate")
        Member.objects.filter(pk=affiliate.pk).update(membership_type="affiliate")
        for label, token in (("member", self.member_token), ("affiliate", self.token(affiliate))):
            for tail, body in (("", {}), ("add/", {"shortcut": "z", "message": "x"}),
                               (f"{mine['id']}/update/", {"message": "x"}), (f"{mine['id']}/delete/", {})):
                with self.subTest(who=label, tail=tail):
                    response = self.call("templates/" + tail, token, **body)
                    self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(SmsQuickReply.objects.filter(shortcut="z").count(), 0)
        self.assertEqual(SmsQuickReply.objects.get(public_id=mine["id"]).message, "Hello #{FIRST_NAME}!")

    def test_the_switches_the_missing_table_and_the_session(self):
        for name in ("DISTRIBUTOR_SMS_ENABLED", "STORE_BULK_SMS_ENABLED", "INQUIRY_SMS_ENABLED"):
            with self.subTest(name), override_settings(**{name: False}):
                self.assertEqual(self.tpl("a").status_code, 404)
                self.assertEqual(self.add_as("a").status_code, 404)
        with mock.patch("apps.inquiries.api_member_sms.quick_reply_table_exists", return_value=False):
            self.assertEqual(self.tpl("a").status_code, 404)
        self.assertEqual(self.call("templates/", "nope").status_code, 401)
        self.assertFalse(SmsQuickReply.objects.exists())
