"""S2 (ClickUp z8uq9mpu7e): the store owner's Store Contacts routes of the Santé Dashboard,
/storefront/v1/member/owner/contacts/... They must give the dash's answers (JSON and 201/204), behind the S0
owner gate, for the store's own contacts only, with the audit label "(Santé Dashboard)". Every name and number
is made up."""
import json
import os
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import AccountAuditEvent
from apps.common.masking import mask_mobile
from apps.inbox import auto_groups
from apps.inbox.models import Contact, ContactGroup
from apps.inquiries.tests.base import switched_on
from apps.members import retention as member_retention, sessions
from apps.members.models import DistributorInvite, Member
from apps.members.tests.base import NOT_FOUND
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import new_member
from apps.pack.tests.owner_base import OwnerTestCase
from apps.operators.models import OperatorAuditEntry
from apps.sites.models import Site
from apps.storefront.tests.base import SECRET

HOST = "anas-store.negosyotest.com"
BEN_HOST = "bens-store.negosyotest.com"
BASE = "/storefront/v1/member/owner/"
ANA = {"first_name": "Ana", "last_name": "Sample", "mobile": "0917 000 0201"}
BEN = {"first_name": "Ben", "last_name": "Example", "mobile": "+639170000202"}
CSV = "Cora,Dela Cruz,09170000203\nDan,Reyes,09170000204\nbad line"
VIA = "(Santé Dashboard)"
LEGACY_CSV = "username,mobile,first_name,last_name,type,rank,sponsor_username,diamond_username\nLeg01,09170000401,Lea,Cruz,Member,,,\nLeg02,09170000402,Leo,Cruz,,,,\n"


@switched_on
@override_settings(
    STORE_CONTACTS_ENABLED=True, BILLING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True,
    STOREFRONT_SERVER_SECRET=SECRET, SMS_GATEWAY_ENABLED=False,
)
class OwnerContactsCase(OwnerTestCase):
    def setUp(self):
        super().setUp()
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]
        self.dash_base = f"/v1/sites/{self.site_id}/contacts/"
        legacy = override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID=self.site_id)  # the one store the tab is for
        legacy.enable()
        self.addCleanup(legacy.disable)

    def o(self, tail, token=None, host=HOST, **fields):
        body = {"host": host, "token": self.token if token is None else token, **fields}
        path = tail if tail.startswith("members/") else "contacts/" + tail  # the Legacy tab lives under members/
        return self.client.post(BASE + path, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def dash_get(self, tail=""):
        return self.get(self.dash_base + tail)

    def dash_post(self, tail, data):
        return self.post(self.dash_base + tail, data)

    def add_via_owner(self, data=None):
        response = self.o("add/", **(data or ANA))
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def ben(self):
        """Ben's own store with its own linked owner and one contact."""
        ben_client = self.other_client()
        site_id = self.create_site(client=ben_client, subdomain="bens-store")["id"]
        site = Site.objects.get(public_id=site_id)
        member = new_member(site, name="Ben Owner", email="benowner@buyer.test")
        link(site, member)
        token = sessions.create_session(site, member)[1]
        Contact.objects.create(owner_kind="site", site=site, first_name="Zed", mobile="+639170000299",
                               created_by_account=site.account)
        return site, token


class GateTests(OwnerContactsCase):
    def routes(self):
        mine = self.add_via_owner(BEN)
        group = self.o("groups/add/", name="Regulars").json()
        cid, gid = mine["id"], group["id"]
        return [
            ("status/", {}), ("groups/", {}), ("groups/add/", {"name": "X"}),
            (f"groups/{gid}/update/", {"name": "Y"}), (f"groups/{gid}/delete/", {}),
            ("upload/check/", {"text": CSV}), ("upload/save/", {"text": CSV, "expected_new": 2}),
            ("", {}), ("add/", dict(ANA)), (f"{cid}/", {}), (f"{cid}/update/", {"first_name": "Q"}),
            (f"{cid}/delete/", {}), (f"{cid}/main-group/", {}),
            ("members/distributors/", {}), ("members/distributors/add/", {"username": "zz1", "mobile": "09170000411"}),
            ("members/distributors/import/", {"text": LEGACY_CSV}),
            (f"members/{self.buyer.public_id}/inactive/", {}), (f"members/{self.buyer.public_id}/reactivate/", {}),
        ]

    def assert_closed(self, response, label):
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), label)
        self.assertEqual(response["Cache-Control"], "no-store")

    def counts(self):
        return Contact.objects.filter(site=self.site).count(), ContactGroup.objects.filter(site=self.site).count()

    def test_every_route_is_404_for_everyone_but_the_linked_owner(self):
        routes = self.routes()
        before = self.counts()
        ben_site, ben_token = self.ben()
        cases = {
            "signed out": {"token": ""}, "garbage token": {"token": "nope"},
            "non-owner member": {"token": self.buyer_token},
            "another site's owner": {"token": ben_token},
            "unknown host": {"host": "nowhere.negosyotest.com"},
        }
        for label, kwargs in cases.items():
            for tail, fields in routes:
                with self.subTest(case=label, route=tail):
                    self.assert_closed(self.o(tail, **kwargs, **fields), f"{label} {tail}")
        link(self.site, None)
        for tail, fields in routes:
            with self.subTest(case="unlinked", route=tail):
                self.assert_closed(self.o(tail, **fields), f"unlinked {tail}")
        link(self.site, self.owner)
        member_retention.blank_members([self.site], only_member=self.owner, ignore_switch=True)
        for tail, fields in routes:
            with self.subTest(case="erased", route=tail):
                self.assert_closed(self.o(tail, **fields), f"erased {tail}")
        self.assertEqual(before, self.counts())  # nothing a stranger sent changed anything
        self.assertEqual(DistributorInvite.objects.filter(site=self.site).count(), 0)

    def test_the_server_credential_is_required(self):
        response = self.client.post(BASE + "contacts/status/", {"host": HOST, "token": self.token},
                                    content_type="application/json", secure=True)
        self.assertEqual(response.status_code, 401)

    def test_a_missing_required_field_is_the_dash_400_for_the_owner_only(self):
        for tail, field in (("add/", "first_name"), ("groups/add/", "name"), ("upload/check/", "text")):
            mine = self.o(tail)
            self.assertEqual((mine.status_code, mine.json()["error"]["code"]), (400, "invalid_request"), tail)
            self.assertIn(field, mine.json()["error"]["fields"])
            self.assert_closed(self.o(tail, token="nope"), f"stranger {tail}")
        both = self.o("upload/save/", text="x")
        self.assertEqual(list(both.json()["error"]["fields"]), ["expected_new"])

    def test_unknown_body_keys_are_refused_on_every_route(self):
        for tail, fields in self.routes():
            with self.subTest(route=tail):
                response = self.o(tail, surprise="x", **fields)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_request"), tail)

    def test_a_switch_that_is_off_answers_404_and_billing_only_403(self):
        with override_settings(STORE_CONTACTS_ENABLED=False):
            for tail in ("status/", "", "groups/"):
                self.assertEqual(self.o(tail).status_code, 404, tail)
            self.assertEqual(self.dash_get("status/").status_code, 404)
        with override_settings(INQUIRIES_ENABLED=False):
            self.assertEqual(self.o("status/").status_code, 404)
        self.assertEqual(self.o("status/").status_code, 200)
        position = mock.Mock(billing_only=True)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=position):
            for tail, fields in (("status/", {}), ("add/", dict(ANA))):
                response = self.o(tail, **fields)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "billing_only"), tail)
            self.assertEqual(self.o("status/", token="nope").status_code, 404)  # the gate comes first
        self.assertEqual(Contact.objects.filter(site=self.site).count(), 0)


def bare(body):
    """The owner list rows carry the full `mobile` the dash rows lack (MY-TEAM-CONTACTS-COLUMNS); drop it to compare."""
    if isinstance(body, dict) and "results" in body:
        body = {**body, "results": [{k: v for k, v in row.items() if k not in ("mobile", "rank", "rank_label", "progress")} for row in body["results"]]}
        body.pop("courses", None)  # H69-FIX-1: the owner list's course columns, tested in test_owner_contacts_courses.py
    return body


class ParityTests(OwnerContactsCase):
    def test_status_groups_and_list_are_the_dash_answers(self):
        self.dash_post("", ANA)
        self.dash_post("groups/", {"name": "Regulars"})
        for owner, dash in (("status/", "status/"), ("groups/", "groups/"), ("", "")):
            with self.subTest(route=owner):
                mine = self.o(owner)
                body = bare(mine.json())
                if owner == "status/":
                    self.assertEqual(body.pop("referrals"), 0)  # the one owner-only count (My referrals)
                self.assertEqual((mine.status_code, body), (200, self.dash_get(dash).json()))
                self.assertEqual(mine["Cache-Control"], "no-store")
        self.assertEqual(self.o("status/").json()["count"], 1)

    def test_list_filters_search_and_paging_match_the_dash(self):
        group = self.dash_post("groups/", {"name": "Regulars"}).json()
        for i in range(5):
            self.dash_post("", {"first_name": f"Pat{i}", "mobile": f"+63917000030{i}",
                                "groups": [group["id"]] if i < 3 else []})
        self.assertEqual(bare(self.o("", group=group["id"]).json()), self.dash_get(f"?group={group['id']}").json())
        self.assertEqual(bare(self.o("", q="pat1").json()), self.dash_get("?q=pat1").json())
        first = bare(self.o("", limit=2).json())
        self.assertEqual(first, self.dash_get("?limit=2").json())
        self.assertEqual(len(first["results"]), 2)
        self.assertEqual(bare(self.o("", limit=2, cursor=first["next"]).json()),
                         self.dash_get(f"?limit=2&cursor={first['next']}").json())
        short = self.o("", q="x")
        self.assertEqual((short.status_code, short.json()), (self.dash_get("?q=x").status_code, self.dash_get("?q=x").json()))

    def test_add_is_201_with_the_dash_row_and_the_dash_refusals(self):
        mine = self.o("add/", **ANA)
        self.assertEqual(mine.status_code, 201)
        dash = self.dash_post("", {**ANA, "mobile": "0917 000 0299"})
        self.assertEqual(dash.status_code, 201)
        shape = lambda row: sorted(row)
        self.assertEqual(shape(mine.json()), shape(dash.json()))
        self.assertEqual({k: v for k, v in mine.json().items() if k in ("first_name", "last_name", "groups", "opted_out")},
                         {k: v for k, v in dash.json().items() if k in ("first_name", "last_name", "groups", "opted_out")})
        again, dash_again = self.o("add/", **ANA), self.dash_post("", ANA)  # the same number again
        self.assertEqual((again.status_code, again.json()), (dash_again.status_code, dash_again.json()))
        bad, dash_bad = self.o("add/", first_name="Zed", mobile="123"), self.dash_post("", {"first_name": "Zed", "mobile": "123"})
        self.assertEqual((bad.status_code, bad.json()), (dash_bad.status_code, dash_bad.json()))

    def test_detail_edit_main_group_and_delete_match_the_dash(self):
        row = self.add_via_owner()
        cid = row["id"]
        self.assertEqual(self.o(f"{cid}/").json(), self.dash_get(f"{cid}/").json())
        self.assertIn("main_group", self.o(f"{cid}/").json())
        self.assertEqual(self.o(f"{cid}/main-group/").json(), self.dash_get(f"{cid}/main-group/").json())
        edited = self.o(f"{cid}/update/", first_name="Anna", groups=[])
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.json()["first_name"], "Anna")
        self.assertEqual(edited.json()["last_name"], "Sample")  # only what was sent changes
        self.assertEqual(self.o(f"{cid}/").json()["first_name"], "Anna")
        bad = self.o(f"{cid}/update/", first_name=None)
        dash_bad = self.send("patch", self.dash_base + f"{cid}/", {"first_name": None})
        self.assertEqual((bad.status_code, bad.json()), (dash_bad.status_code, dash_bad.json()))
        gone = self.o(f"{cid}/delete/")
        self.assertEqual((gone.status_code, gone.content), (204, b""))
        self.assertEqual(gone["Cache-Control"], "no-store")
        for tail in (f"{cid}/", f"{cid}/main-group/", f"{cid}/update/", f"{cid}/delete/", "cont_missing/"):
            self.assertEqual(self.o(tail).status_code, 404, tail)

    def test_groups_add_rename_delete_match_the_dash(self):
        made = self.o("groups/add/", name="Regulars")
        self.assertEqual((made.status_code, made.json()["name"]), (201, "Regulars"))
        taken, dash_taken = self.o("groups/add/", name="Regulars"), self.dash_post("groups/", {"name": "Regulars"})
        self.assertEqual((taken.status_code, taken.json()), (dash_taken.status_code, dash_taken.json()))
        gid = made.json()["id"]
        contact = self.add_via_owner()
        self.o(f"{contact['id']}/update/", groups=[gid])
        renamed = self.o(f"groups/{gid}/update/", name="VIPs")
        self.assertEqual((renamed.status_code, renamed.json()["name"]), (200, "VIPs"))
        self.assertEqual(self.o("groups/").json(), self.dash_get("groups/").json())
        gone = self.o(f"groups/{gid}/delete/")
        self.assertEqual((gone.status_code, gone.content), (204, b""))
        self.assertEqual(self.o(f"groups/{gid}/delete/").status_code, 404)
        self.assertTrue(Contact.objects.filter(public_id=contact["id"]).exists())  # the contacts stay

    @override_settings(SANTE_AUTO_GROUPS_ENABLED=True)
    def test_built_in_groups_are_refused_as_on_the_dash(self):
        auto_groups.ensure_builtin(self.site)
        groups = self.o("groups/").json()
        self.assertEqual(groups, self.dash_get("groups/").json())
        builtin = next(g for g in groups if g.get("builtin"))
        for tail, fields in ((f"groups/{builtin['id']}/update/", {"name": "Nope"}), (f"groups/{builtin['id']}/delete/", {})):
            response = self.o(tail, **fields)
            self.assertEqual(response.status_code, 400, tail)
            self.assertEqual(response.json()["error"]["code"], "auto_group")

    def test_upload_check_and_save_match_the_dash(self):
        check, dash = self.o("upload/check/", text=CSV), self.dash_post("upload/check/", {"text": CSV})
        self.assertEqual((check.status_code, check.json()), (200, dash.json()))
        self.assertEqual((check.json()["new"], len(check.json()["refused"])), (2, 1))
        self.assertEqual(Contact.objects.filter(site=self.site).count(), 0)  # a check saves nothing
        wrong = self.o("upload/save/", text=CSV, expected_new=5)
        dash_wrong = self.dash_post("upload/save/", {"text": CSV, "expected_new": 5})
        self.assertEqual((wrong.status_code, wrong.json()), (dash_wrong.status_code, dash_wrong.json()))
        saved = self.o("upload/save/", text=CSV, expected_new=2)
        self.assertEqual(saved.status_code, 201)
        self.assertEqual(Contact.objects.filter(site=self.site, owner_kind="site").count(), 2)
        again = self.o("upload/check/", text=CSV).json()
        self.assertEqual((again["new"], again["already"]), (0, 2))
        self.assertEqual(again, self.dash_post("upload/check/", {"text": CSV}).json())

    def test_an_oversized_upload_is_refused_as_on_the_dash(self):
        big = "\n".join(f"P{i},X,09{i:09d}" for i in range(60000))
        mine, dash = self.o("upload/check/", text=big), self.dash_post("upload/check/", {"text": big})
        self.assertEqual((mine.status_code, mine.json()), (dash.status_code, dash.json()))


class ReferralsFilterTests(OwnerContactsCase):
    def test_the_filter_keeps_only_contacts_who_are_members_the_owner_referred(self):
        mine = new_member(self.site, name="Rita Referred", email="rita@buyer.test", referred_by=self.owner)
        other = new_member(self.site, name="Olga Other", email="olga@buyer.test", referred_by=self.buyer)
        for member in (mine, other, self.buyer):
            Contact.objects.create(owner_kind="site", site=self.site, first_name=member.full_name.split()[0],
                                   mobile=member.mobile, created_by_account=self.site.account)
        Contact.objects.create(owner_kind="site", site=self.site, first_name="Typed", mobile="+639170000777",
                               created_by_account=self.site.account)
        every = self.o("").json()
        self.assertEqual(every["count"], 4)
        filtered = self.o("", referrals=True).json()
        self.assertEqual((filtered["count"], [r["first_name"] for r in filtered["results"]]), (1, ["Rita"]))
        self.assertEqual(self.o("", referrals=False).json()["count"], 4)
        status = self.o("status/").json()
        self.assertEqual((status["count"], status["referrals"]), (4, 1))

    def test_another_stores_referrals_never_show(self):
        ben_site, ben_token = self.ben()
        theirs = new_member(ben_site, name="Rita Referred", email="ritab@buyer.test")
        Contact.objects.create(owner_kind="site", site=ben_site, first_name="Rita", mobile=theirs.mobile,
                               created_by_account=ben_site.account)
        self.assertEqual(self.o("", referrals=True).json()["count"], 0)
        self.assertEqual(self.o("status/").json()["referrals"], 0)


class AuditTests(OwnerContactsCase):
    def events(self):
        return list(AccountAuditEvent.objects.filter(event__startswith="store_").order_by("pk"))

    def test_the_owner_calls_write_the_store_audit_with_the_label_and_the_dash_calls_do_not(self):
        row = self.add_via_owner()
        cid = row["id"]
        self.o(f"{cid}/")
        self.o(f"{cid}/update/", first_name="Anna")
        self.o("upload/save/", text=CSV, expected_new=2)
        gid = self.o("groups/add/", name="Regulars").json()["id"]
        self.o(f"groups/{gid}/update/", name="VIPs")
        self.o(f"groups/{gid}/delete/")
        self.o(f"{cid}/delete/")
        mine = self.events()
        self.assertEqual([e.event for e in mine], [
            "store_contact_added", "store_contact_opened", "store_contact_edited", "store_contact_uploaded",
            "store_group_added", "store_group_renamed", "store_group_removed", "store_contact_deleted",
        ])
        for e in mine:
            self.assertEqual((e.account_id, e.detail.get("via"), e.detail.get("site")),
                             (self.site.account_id, VIA, self.site.public_id))
        text = json.dumps([e.detail for e in mine])
        for probe in ("Ana", "Sample", "Anna", "Olive", "0917", "9170000201", "Regulars", "VIPs", "Cora"):
            self.assertNotIn(probe, text)
        AccountAuditEvent.objects.filter(event__startswith="store_").delete()
        dash_row = self.dash_post("", BEN).json()
        self.dash_get(f"{dash_row['id']}/")
        dash_events = self.events()
        self.assertEqual([e.event for e in dash_events], ["store_contact_added", "store_contact_opened"])
        for e in dash_events:
            self.assertNotIn("via", e.detail)

    def test_a_search_by_number_is_audited_with_the_label(self):
        self.add_via_owner()
        self.o("", q="09170000201")
        found = [e for e in self.events() if e.event == "store_contact_found"]
        self.assertEqual([e.detail.get("via") for e in found], [VIA])

    def test_an_owner_write_is_attributed_to_the_sites_account(self):
        row = self.add_via_owner()
        contact = Contact.objects.get(public_id=row["id"])
        self.assertEqual((contact.owner_kind, contact.site_id, contact.created_by_account_id),
                         ("site", self.site.pk, self.site.account_id))


class FullMobileTests(OwnerContactsCase):
    def test_the_owner_list_shows_the_full_mobile_and_the_dash_list_stays_masked(self):
        self.dash_post("", ANA)
        row = self.o("").json()["results"][0]
        self.assertEqual(row["mobile"], "+639170000201")
        self.assertEqual(row["mobile_masked"], mask_mobile("+639170000201"))
        self.assertNotEqual(row["mobile"], row["mobile_masked"])
        dash_row = self.dash_get().json()["results"][0]
        self.assertNotIn("mobile", dash_row)
        self.assertEqual(dash_row["mobile_masked"], row["mobile_masked"])

    def test_another_stores_owner_cannot_see_these_numbers(self):
        self.add_via_owner()
        ben_site, ben_token = self.ben()
        theirs = self.o("", host=BEN_HOST, token=ben_token).json()
        self.assertEqual([r["mobile"] for r in theirs["results"]], ["+639170000299"])
        self.assertNotIn("0201", str(theirs))
        self.assertEqual(self.o("", token=ben_token).status_code, 404)  # their token on this store's host
        self.assertEqual(self.o("", token=self.buyer_token).status_code, 404)  # a non-owner member


class IsolationTests(OwnerContactsCase):
    def test_only_this_stores_contacts_are_reachable(self):
        mine = self.add_via_owner()
        ben_site, ben_token = self.ben()
        theirs = Contact.objects.get(site=ben_site)
        staff = get_user_model().objects.create_user("hqstaff", password="pw", is_staff=True)
        member_contact = Contact.objects.create(owner_kind="member", site=self.site, member=self.owner,
                                                first_name="Mel", mobile="+639170000250")
        hq_contact = Contact.objects.create(owner_kind="hq", first_name="Hq", mobile="+639170000251", created_by=staff)
        listed = self.o("").json()
        self.assertEqual([r["id"] for r in listed["results"]], [mine["id"]])
        self.assertEqual(self.o("status/").json()["count"], 1)
        for other in (theirs, member_contact, hq_contact):
            for tail in (f"{other.public_id}/", f"{other.public_id}/main-group/", f"{other.public_id}/update/",
                         f"{other.public_id}/delete/"):
                with self.subTest(contact=other.owner_kind, route=tail):
                    self.assertEqual(self.o(tail, first_name="X").status_code if tail.endswith("update/")
                                     else self.o(tail).status_code, 404)
            other.refresh_from_db()  # still there, untouched
            self.assertNotEqual(other.first_name, "X")
        # a number the owner holds as a distributor contact is still free to add to the store
        self.assertEqual(self.o("add/", first_name="Mel", mobile="+639170000250").status_code, 201)
        self.o("upload/save/", text=CSV, expected_new=2)
        self.assertEqual(Contact.objects.filter(site=ben_site, owner_kind="site").count(), 1)
        ben_list = self.o("", host=BEN_HOST, token=ben_token).json()
        self.assertEqual([r["id"] for r in ben_list["results"]], [theirs.public_id])

    def test_another_stores_group_id_is_not_usable(self):
        ben_site, _ = self.ben()
        group = ContactGroup.objects.create(owner_kind="site", site=ben_site, name="BenOnly")
        for tail, fields in ((f"groups/{group.public_id}/update/", {"name": "Mine"}), (f"groups/{group.public_id}/delete/", {})):
            self.assertEqual(self.o(tail, **fields).status_code, 404, tail)
        group.refresh_from_db()
        self.assertEqual(group.name, "BenOnly")
        row = self.add_via_owner()
        refused = self.o(f"{row['id']}/update/", groups=[group.public_id])
        self.assertGreaterEqual(refused.status_code, 400)
        added = self.o("add/", first_name="Q", mobile="+639170000260", groups=[group.public_id])
        self.assertEqual(added.status_code, refused.status_code)
        self.assertEqual(group.contacts.count(), 0)


class LegacyTabTests(OwnerContactsCase):
    """The dash Contacts page's Legacy Distributor tab (apps/members/api_distributors.py)."""

    def dash_url(self, tail=""):
        return f"/v1/sites/{self.site_id}/members/distributors/{tail}"

    def bare(self, body):
        """The owner answer without the full `mobile` of each row (the dash rows never carry it)."""
        rows = body["distributors"] if "distributors" in body else [body]
        for r in rows:
            r.pop("mobile", None)
        return body

    def strip(self, row):
        return {k: v for k, v in row.items() if k != "invite_id"}

    def test_list_add_and_import_are_the_dash_answers(self):
        self.assertEqual(self.bare(self.o("members/distributors/").json()), self.get(self.dash_url()).json())
        mine = self.o("members/distributors/add/", username="Anna01", mobile="0917 000 0411", first_name="Anna",
                      last_name="Cruz", type="Member", rank="Gold ED", sponsor_username="boss")
        dash = self.post(self.dash_url(), {"username": "Anna02", "mobile": "0917 000 0412", "first_name": "Anna",
                                           "last_name": "Cruz", "type": "Member", "rank": "Gold ED", "sponsor_username": "boss"})
        self.assertEqual((mine.status_code, dash.status_code), (201, 201))
        self.assertEqual(sorted(self.bare(mine.json())), sorted(dash.json()))
        self.assertEqual(mine.json()["mobile_masked"], "+63917***0411")
        self.assertEqual(mine["Cache-Control"], "no-store")
        again, dash_again = (self.o("members/distributors/add/", username="anna01", mobile="09179990000"),
                             self.post(self.dash_url(), {"username": "anna01", "mobile": "09179990000"}))
        self.assertEqual((again.status_code, again.json()), (dash_again.status_code, dash_again.json()))
        listed = self.o("members/distributors/", state="unclaimed", q="anna", page=1)
        self.assertEqual(self.bare(listed.json()), self.get(self.dash_url("?state=unclaimed&q=anna&page=1")).json())
        self.assertEqual(self.o("members/distributors/", state="nonsense").json(), self.o("members/distributors/").json())
        self.assertNotIn("mobile", self.get(self.dash_url()).json()["distributors"][0])
        imported = self.o("members/distributors/import/", text=LEGACY_CSV)
        self.assertEqual((imported.status_code, imported.json()["counts"]["new"]), (200, 2))
        again = self.o("members/distributors/import/", text=LEGACY_CSV).json()
        self.assertEqual(again, self.post(self.dash_url("import/"), {"text": LEGACY_CSV}).json())
        self.assertEqual(DistributorInvite.objects.filter(site=self.site).count(), 4)

    def test_owner_route_overseas_and_claimed_override_z8uq9mw4py(self):
        from apps.members.models import MemberContactAudit, MemberSecurityHold

        invite = DistributorInvite.objects.create(site=self.site, username="ov1", mobile="+639170000711", full_name="Ov One")
        tail = f"members/distributors/{invite.public_id}/edit/"
        row = self.o(tail, first_name="Ov", mobile="00966537360213")
        self.assertEqual((row.status_code, row.json()["mobile"]), (200, "+966537360213"))
        bad = self.o(tail, first_name="Ov", mobile="+9665")
        self.assertEqual(bad.json()["error"]["fields"]["mobile"], ["Enter a valid mobile number."])
        member = Member.objects.create(site=self.site, full_name="Cl", mobile="+639170000712", email="c@x.test",
                                       membership_type="distributor", mobile_state="verified", email_state="verified")
        claimed = DistributorInvite.objects.create(site=self.site, username="cl1", mobile="+639170000712", full_name="Cl",
                                                   claimed_at=timezone.now(), claimed_member=member)
        done = self.o(f"members/distributors/{claimed.public_id}/edit/", first_name="Cl", mobile="+966537360214", email="n@x.test")
        self.assertEqual(done.status_code, 200, done.content)
        body = done.json()
        self.assertEqual((body["mobile"], body["email"], body["contact_pending"]), ("+966537360214", "n@x.test", True))
        self.assertIsNotNone(body["hold_until"])
        audit = MemberContactAudit.objects.filter(member=member).first()
        self.assertEqual((audit.kind, audit.actor_type, audit.actor_ref), ("subscriber_recovery", "subscriber", self.site.account.pk))
        self.assertTrue(audit.actor_label.endswith("(Santé Dashboard)"), audit.actor_label)
        self.assertEqual(MemberSecurityHold.objects.filter(member=member).count(), 1)

    def test_edit_route_is_the_dash_answer_and_audits_via_the_dashboard(self):  # LEGACY-DIST-EDIT
        invite = DistributorInvite.objects.create(site=self.site, username="ed1", mobile="+639170000611", full_name="Ed Old",
                                                  rank="director")
        tail = f"members/distributors/{invite.public_id}/edit/"
        done = self.o(tail, first_name="Edwin", last_name="Cruz", mobile="0917 000 0612")
        self.assertEqual((done.status_code, done["Cache-Control"]), (200, "no-store"))
        row = done.json()
        self.assertEqual((row["name"], row["mobile_masked"], row["rank"], row["username"]),
                         ("Edwin Cruz", "+63917***0612", "director", "ed1"))
        self.assertEqual(row["mobile"], "+639170000612")  # the owner routes carry the full number
        entry = OperatorAuditEntry.objects.get(action="members_distributor_edited")
        self.assertEqual(entry.detail, {"invite": invite.public_id, "fields": ["full_name", "mobile"], "via": "(Santé Dashboard)"})
        self.assertEqual(self.o(tail, first_name="Edwin", last_name="Cruz", mobile="09170000612").status_code, 200)
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_distributor_edited").count(), 1)
        bad = self.o(tail, first_name="Edwin", mobile="123")
        self.assertEqual((bad.status_code, list(bad.json()["error"]["fields"])), (400, ["mobile"]))
        self.assertEqual(self.o("members/distributors/inv_missing/edit/", first_name="A", mobile="09170000612").status_code, 404)
        invite.refresh_from_db()
        invite.claimed_at = timezone.now()
        invite.save()
        refused = self.o(tail, first_name="Zed", mobile="09170000699")  # claimed, no Member to carry it: refused as before
        self.assertEqual((refused.status_code, refused.json()["error"]["fields"]["mobile"]),
                         (400, ["This member changes their mobile number in their own Account."]))
        invite.refresh_from_db()
        self.assertEqual(invite.full_name, "Edwin Cruz")
        entry = OperatorAuditEntry.objects.get(action="members_distributor_edited")
        self.assertNotIn("0612", str(entry.detail))  # the full mobile never reaches the audit

    def test_mobile_search_works_on_the_owner_route_and_the_dash_route(self):  # LEGACY-LIST-MOBILE-SEARCH
        DistributorInvite.objects.create(site=self.site, username="anna", mobile="+639531030043", full_name="Anna")
        DistributorInvite.objects.create(site=self.site, username="other", mobile="+639531030044", full_name="Other")
        for q in ("09531030043", "639531030043", "+639531030043", "0953 103 0043", "0953-103-0043"):
            owner = self.o("members/distributors/", q=q).json()
            self.assertEqual([r["username"] for r in owner["distributors"]], ["anna"], q)
            self.assertEqual(owner["distributors"][0]["mobile"], "+639531030043")
            dash = self.get(self.dash_url("?q=" + q.replace("+", "%2B").replace(" ", "%20"))).json()
            self.assertEqual([r["username"] for r in dash["distributors"]], ["anna"], q)
            self.assertNotIn("mobile", dash["distributors"][0])
        self.assertEqual(self.o("members/distributors/", q="0953103").json()["distributors"], [])
        self.assertEqual(self.o("members/distributors/", q="09531030043", state="claimed").json()["distributors"], [])
        self.assertEqual(len(self.o("members/distributors/", q="09531030043", state="unclaimed").json()["distributors"]), 1)

    def test_owner_rows_carry_the_full_mobile_and_a_claimed_row_the_members_own(self):  # LEGACY-DIST-TABLE-REWORK
        member = new_member(self.site, name="Mia M", email="mia@buyer.test")
        member.mobile = "+639170000777"
        member.save(update_fields=["mobile"])
        DistributorInvite.objects.create(site=self.site, username="mia", mobile="+639170000700", full_name="Mia M",
                                         claimed_at=timezone.now(), claimed_member=member)
        un = DistributorInvite.objects.create(site=self.site, username="un1", mobile="+639170000701", full_name="Un One")
        rows = {r["username"]: r for r in self.o("members/distributors/").json()["distributors"]}
        self.assertEqual((rows["mia"]["mobile"], rows["un1"]["mobile"]), ("+639170000777", "+639170000701"))
        self.assertEqual(rows["un1"]["mobile_masked"], "+63917***0701")
        for row in self.get(self.dash_url()).json()["distributors"]:
            self.assertNotIn("mobile", row)
        for answer in (self.o(f"members/distributors/{un.public_id}/rank/", rank="director"),
                       self.o("members/distributors/add/", username="new1", mobile="09170000702")):
            self.assertIn("mobile", answer.json())
            self.assertEqual(answer["Cache-Control"], "no-store")
        self.assertNotIn("mobile", self.patch(self.dash_url(f"{un.public_id}/"), {"first_name": "Z"}).json())

    def test_import_needs_text_and_switch_and_billing_rules_apply(self):
        missing = self.o("members/distributors/import/")
        self.assertEqual((missing.status_code, list(missing.json()["error"]["fields"])), (400, ["text"]))
        with override_settings(MEMBERS_ENABLED=False):
            for tail, fields in (("members/distributors/", {}), ("members/distributors/add/", {"username": "a"}),
                                 ("members/distributors/import/", {"text": "x"})):
                self.assertEqual(self.o(tail, **fields).status_code, 404, tail)
        with mock.patch("apps.members.api_owner_orders.billing.position", return_value=mock.Mock(billing_only=True)):
            response = self.o("members/distributors/")
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "billing_only"))

    def test_audit_carries_the_label_and_only_this_site_is_reached(self):
        self.o("members/distributors/add/", username="Anna01", mobile="09170000411")
        self.o("members/distributors/import/", text=LEGACY_CSV)
        self.post(self.dash_url(), {"username": "Dash01", "mobile": "09170000421"})
        rows = {e.action: e for e in OperatorAuditEntry.objects.filter(
            action__in=("members_distributor_added", "members_distributors_imported")).order_by("pk")}
        self.assertEqual(rows["members_distributors_imported"].detail["via"], VIA)
        added = list(OperatorAuditEntry.objects.filter(action="members_distributor_added").order_by("pk"))
        self.assertEqual([e.detail.get("via") for e in added], [VIA, None])
        ben_site, ben_token = self.ben()
        DistributorInvite.objects.create(site=ben_site, username="benleg", mobile="+639170000431")
        names = [r["username"] for r in self.o("members/distributors/").json()["distributors"]]
        self.assertNotIn("benleg", names)
        self.assertEqual(self.o("members/distributors/", host=BEN_HOST, token=ben_token).status_code, 404)  # not the allowed store


class RankFilterTests(OwnerContactsCase):
    """CONTACTS-FILTER-BAR-2: `kind` and `rank` on the owner list, ANDed with group, referrals and the search."""

    def person(self, first, mobile, rank=None, kind="distributor", site=None, **extra):
        site = site or self.site
        claimed = Member.objects.create(site=site, full_name=first, mobile=mobile, email=f"{first.lower()}{mobile[-4:]}@buyer.test",
                                        membership_type=kind, mobile_state="verified")  # claimed: only claimed people count
        DistributorInvite.objects.create(site=site, username=f"u{mobile[-4:]}", mobile=mobile, full_name=first,
                                         rank=rank, membership_type=kind, claimed_member=claimed)
        return Contact.objects.create(owner_kind="site", site=site, first_name=first, mobile=mobile,
                                      created_by_account=site.account, **extra)

    def names(self, **fields):
        response = self.o("", **fields)
        self.assertEqual(response.status_code, 200, response.content)
        return sorted(r["first_name"] for r in response.json()["results"])

    def setUp(self):
        super().setUp()
        self.person("Mia", "+639170001001", kind="member")
        self.person("Dan", "+639170001002")
        self.person("Dora", "+639170001003", rank="director")
        self.person("Sid", "+639170001004", rank="senior_director")
        self.person("Eli", "+639170001005", rank="executive_director")
        self.person("Dee", "+639170001006", rank="diamond_ed")
        Contact.objects.create(owner_kind="site", site=self.site, first_name="Plain", mobile="+639170001007",
                               created_by_account=self.site.account)

    def test_kind_member_and_distributor(self):
        self.assertEqual(len(self.names()), 7)
        self.assertEqual(self.names(kind="member"), ["Mia"])
        self.assertEqual(self.names(kind="distributor"), ["Dan", "Dee", "Dora", "Eli", "Sid"])  # every rank above Member

    def test_rows_carry_rank_and_rank_label(self):  # RANKS-CHIP-ACTUAL-RANK
        rows = {r["first_name"]: r for r in self.o("").json()["results"]}
        self.assertEqual((rows["Dora"]["rank"], rows["Dora"]["rank_label"]), ("director", "Director"))
        self.assertEqual((rows["Eli"]["rank"], rows["Eli"]["rank_label"]), ("executive_director", "Executive Director"))
        self.assertEqual((rows["Dan"]["rank"], rows["Dan"]["rank_label"]), ("distributor", "Distributor"))
        self.assertEqual((rows["Mia"]["rank"], rows["Mia"]["rank_label"]), ("member", "Member"))
        self.assertEqual((rows["Plain"]["rank"], rows["Plain"]["rank_label"]), ("", ""))  # no status: blank
        dash = self.dash_get("").json()["results"][0]
        self.assertNotIn("rank", dash)  # the dash route is unchanged
        self.assertNotIn("rank_label", dash)

    def test_rank_lookup_does_not_grow_with_the_rows(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            self.o("", limit=2)
        with CaptureQueriesContext(connection) as many:
            self.o("", limit=7)
        self.assertEqual(len(few), len(many))

    def test_one_rank(self):
        self.assertEqual(self.names(rank="director"), ["Dora"])
        self.assertEqual(self.names(rank="distributor"), ["Dan"])
        self.assertEqual(self.names(rank="gold_ed"), [])

    def test_filters_combine_with_and(self):
        self.assertEqual(self.names(kind="distributor", rank="director"), ["Dora"])
        self.assertEqual(self.names(kind="member", rank="director"), [])
        self.assertEqual(self.names(kind="distributor", q="Di"), [])
        self.assertEqual(self.names(kind="distributor", q="Do"), ["Dora"])
        group = self.o("groups/add/", name="Regulars").json()
        Dora = Contact.objects.get(first_name="Dora")
        self.assertEqual(self.o(f"{Dora.public_id}/update/", groups=[group["id"]]).status_code, 200)
        self.assertEqual(self.names(kind="distributor", group=group["id"]), ["Dora"])
        self.assertEqual(self.names(rank="diamond_ed", group=group["id"]), [])

    def test_with_referrals(self):
        referred = new_member(self.site, name="Dora Ref", email="doraref@buyer.test", referred_by=self.owner)
        Contact.objects.filter(first_name="Dora").update(mobile=referred.mobile)
        Member.objects.filter(pk=referred.pk).update(membership_type="distributor", mobile_state="verified")
        DistributorInvite.objects.filter(username="u1003").update(mobile=referred.mobile, claimed_member=referred)
        self.assertEqual(self.names(referrals=True, rank="director"), ["Dora"])
        self.assertEqual(self.names(referrals=True, rank="diamond_ed"), [])

    def test_paging_counts_the_filtered_total(self):
        body = self.o("", kind="distributor", limit=2).json()
        self.assertEqual((body["count"], len(body["results"]), bool(body["next"])), (5, 2, True))

    def test_unclaimed_legacy_rows_never_match_the_filters_and_carry_no_chip(self):  # MYTEAM-CLAIMED-ONLY
        DistributorInvite.objects.create(site=self.site, username="waiting", mobile="+639170001099", rank="director",
                                         membership_type="distributor")
        Contact.objects.create(owner_kind="site", site=self.site, first_name="Wait", mobile="+639170001099",
                               created_by_account=self.site.account)
        self.assertEqual(self.names(rank="director"), ["Dora"])
        self.assertNotIn("Wait", self.names(kind="distributor"))
        rows = {r["first_name"]: r for r in self.o("").json()["results"]}
        self.assertEqual((rows["Wait"]["rank"], rows["Wait"]["rank_label"]), ("", ""))  # MYTEAM-TAG-CLAIMED-ONLY

    def test_an_unknown_code_is_400_and_the_dash_ignores_the_params(self):
        for fields in ({"kind": "boss"}, {"rank": "king"}):
            self.assertEqual(self.o("", **fields).status_code, 400)
        self.assertEqual(self.dash_get("?rank=director").json()["count"], 7)

    def test_another_stores_people_never_match(self):
        ben_site, ben_token = self.ben()
        self.person("Bob", "+639170002001", rank="director", site=ben_site)
        self.assertNotIn("Bob", self.names(rank="director"))
        theirs = self.o("", host=BEN_HOST, token=ben_token, rank="director").json()
        self.assertEqual([r["first_name"] for r in theirs["results"]], ["Bob"])


@override_settings(SANTE_AUTO_GROUPS_ENABLED=True)
class AffiliateFilterTests(OwnerContactsCase):
    """MY-TEAM-AFFILIATE-FILTER (Coach Ed, 2026-12-08): All | Affiliates | Members | Distributors, each exclusive. A legacy affiliate
    (membership_type "affiliate", no rank) is in the built-in Affiliates group and never also a Member or a Distributor."""

    def person(self, first, mobile, kind, rank=None, claimed=True, pack=False):
        from django.utils import timezone
        from apps.pack import constants as C
        from apps.pack.models import PackOrder
        member = None
        if claimed:
            member = Member.objects.create(site=self.site, full_name=first, mobile=mobile, email=f"{first.lower()}@x.test",
                                           membership_type=kind, mobile_state="verified")
        DistributorInvite.objects.create(site=self.site, username=f"a{mobile[-4:]}", mobile=mobile, full_name=first, rank=rank,
                                         membership_type=kind, claimed_member=member)
        if pack:
            PackOrder.objects.create(site=self.site, member=member, order_number=f"SMA9{mobile[-4:]}", price_centavos=C.PRICE_CENTAVOS,
                                     buyer_name=first, payment_status=C.VERIFIED, idempotency_key=f"a{mobile[-4:]}",
                                     benefits_active_at=timezone.now())
        Contact.objects.create(owner_kind="site", site=self.site, first_name=first, mobile=mobile, created_by_account=self.site.account)

    def names(self, **fields):
        response = self.o("", **fields)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["count"], len(body["results"]))
        return sorted(r["first_name"] for r in body["results"])

    def setUp(self):
        super().setUp()
        self.person("Mia", "+639170003001", "member", pack=True)
        self.person("Dan", "+639170003002", "distributor")
        self.person("Abe", "+639170003003", "affiliate")
        self.person("Abby", "+639170003004", "affiliate", pack=True)  # even with a pack on file, an affiliate is not a Member
        self.person("Wait", "+639170003005", "affiliate", claimed=False)  # an unclaimed affiliate invite

    def test_the_four_filters_are_exclusive(self):
        self.assertEqual(self.names(kind="affiliate"), ["Abby", "Abe"])
        self.assertEqual(self.names(kind="member"), ["Mia"])
        self.assertEqual(self.names(kind="distributor"), ["Dan"])
        self.assertEqual(len(self.names()), 5)  # All

    def test_the_built_in_affiliates_group_counts_them_and_members_do_not(self):
        from apps.inbox import auto_groups as groups_fill
        groups_fill.reconcile_site(self.site)
        groups = {g["name"]: g for g in self.o("groups/").json()}
        self.assertEqual(list(groups), ["Members", "Distributors", "Executive Directors", "Diamond EDs", "Affiliates"])
        self.assertEqual({k: g["count"] for k, g in groups.items()},
                         {"Members": 1, "Distributors": 1, "Executive Directors": 0, "Diamond EDs": 0, "Affiliates": 2})
        self.assertTrue(groups["Affiliates"]["builtin"])
        self.assertEqual(self.names(group=groups["Affiliates"]["id"]), ["Abby", "Abe"])

    def test_the_chip_says_affiliate_and_the_rank_filter_does_not_match_one(self):
        rows = {r["first_name"]: r for r in self.o("").json()["results"]}
        for name in ("Abe", "Abby"):
            self.assertEqual((rows[name]["rank"], rows[name]["rank_label"]), ("affiliate", "Affiliate"), name)
        # MYTEAM-TAG-CLAIMED-ONLY: the unclaimed affiliate invite carries no tag
        self.assertEqual((rows["Wait"]["rank"], rows["Wait"]["rank_label"]), ("", ""))
        self.assertEqual((rows["Mia"]["rank_label"], rows["Dan"]["rank_label"]), ("Member", "Distributor"))
        self.assertEqual(self.names(rank="member"), ["Mia"])
        self.assertNotIn("Abe", self.names(rank="distributor"))

    def test_an_unclaimed_affiliate_never_matches_the_kind_filter(self):
        self.assertNotIn("Wait", self.names(kind="affiliate"))

    def test_filters_and_with_the_search_and_an_unknown_kind_is_400(self):
        self.assertEqual(self.names(kind="affiliate", q="Abby"), ["Abby"])
        self.assertEqual(self.o("", kind="boss").status_code, 400)


class MyTeamCountMatchesListTests(OwnerContactsCase):
    """MYTEAM-FILTER-COUNT-BUG (z8uq9mq871): the kind and rank filters list exactly the people the built-in group counts
    count (apps/members/auto_groups.statuses_for_site): unclaimed Legacy invites never match."""

    def contact(self, first, mobile):
        return Contact.objects.create(owner_kind="site", site=self.site, first_name=first, mobile=mobile,
                                      created_by_account=self.site.account)

    def member(self, first, mobile, kind, pack=False, invite=None, **invite_fields):
        from django.utils import timezone
        from apps.pack import constants as C
        from apps.pack.models import PackOrder
        member = Member.objects.create(site=self.site, full_name=first, mobile=mobile, email=f"{first.lower()}@x.test",
                                       membership_type=kind, mobile_state="verified")
        if invite:
            DistributorInvite.objects.create(site=self.site, username=f"c{mobile[-4:]}", mobile=mobile, claimed_member=member,
                                             claimed_at=timezone.now(), membership_type=kind, **invite_fields)
        if pack:
            PackOrder.objects.create(site=self.site, member=member, order_number=f"SMP9{mobile[-4:]}", price_centavos=C.PRICE_CENTAVOS,
                                     buyer_name=first, payment_status=C.VERIFIED, idempotency_key=f"k{mobile[-4:]}",
                                     benefits_active_at=timezone.now())
        self.contact(first, mobile)
        return member

    def names(self, **fields):
        response = self.o("", **fields)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["count"], len(body["results"]))
        return sorted(r["first_name"] for r in body["results"])

    def setUp(self):
        super().setUp()
        for i in range(3):  # unclaimed Legacy invites: never counted, never listed
            DistributorInvite.objects.create(site=self.site, username=f"un{i}", mobile=f"+63917100010{i}", membership_type="distributor",
                                             rank=[None, "director", "diamond_ed"][i])
            self.contact(f"Unclaimed{i}", f"+63917100010{i}")
        self.member("Cleo", "+639171000201", "distributor", invite=True)  # claimed distributor, no rank
        self.member("Dora", "+639171000202", "distributor", invite=True, rank="director")
        self.member("Eli", "+639171000203", "distributor", invite=True, rank="gold_ed")
        self.member("Dee", "+639171000204", "distributor", invite=True, rank="diamond_ed")
        self.member("Lea", "+639171000205", "member", invite=True)  # claimed Legacy Member, no pack
        self.member("Pat", "+639171000206", "member", pack=True)  # pack-only member
        self.member("Pam", "+639171000207", "member", pack=True)  # pack member whose number also has an unclaimed distributor invite
        DistributorInvite.objects.create(site=self.site, username="pamdup", mobile="+639171000207", membership_type="distributor", rank="senior_director")

    def counts(self):
        from apps.members import auto_groups as status_map
        found = {}
        for _mobile, _name, status in status_map.statuses_for_site(self.site).values():
            found[status] = found.get(status, 0) + 1
        return found

    def test_member_list_equals_the_members_group_count(self):
        counts = self.counts()
        self.assertEqual(counts["member"], 3)
        self.assertEqual(self.names(kind="member"), ["Lea", "Pam", "Pat"])
        self.assertEqual(len(self.names(kind="member")), counts["member"])

    def test_distributor_list_equals_the_other_three_group_counts(self):
        counts = self.counts()
        self.assertEqual(self.names(kind="distributor"), ["Cleo", "Dee", "Dora", "Eli"])
        self.assertEqual(len(self.names(kind="distributor")),
                         counts["distributor"] + counts["executive_director"] + counts["diamond_ed"])

    def test_rank_filters_match_the_claimed_rank(self):
        self.assertEqual(self.names(rank="distributor"), ["Cleo"])
        self.assertEqual(self.names(rank="director"), ["Dora"])
        self.assertEqual(self.names(rank="gold_ed"), ["Eli"])
        self.assertEqual(self.names(rank="diamond_ed"), ["Dee"])
        self.assertEqual(self.names(rank="member"), ["Lea", "Pam", "Pat"])
        self.assertEqual(self.names(rank="senior_director"), [])  # only an unclaimed invite has it

    def test_unclaimed_invites_never_match(self):
        for fields in ({"kind": "member"}, {"kind": "distributor"}, {"rank": "distributor"}, {"rank": "director"}, {"rank": "diamond_ed"}):
            self.assertFalse([n for n in self.names(**fields) if n.startswith("Unclaimed")], fields)


class SearchUsernameTests(RankFilterTests):
    """MYTEAM-SEARCH-USERNAME (Coach Ed, 2026-12-05): the My Team search also matches a username or an email."""

    def test_claimed_invite_username_matches_case_insensitively(self):
        DistributorInvite.objects.filter(username="u1003").update(username="Dist01")
        for q in ("dist01", "DIST01", "ist0"):
            self.assertEqual(self.names(q=q), ["Dora"], q)

    def test_unclaimed_invite_username_matches(self):
        DistributorInvite.objects.create(site=self.site, username="waiting77", mobile="+639170001098",
                                         membership_type="distributor")
        Contact.objects.create(owner_kind="site", site=self.site, first_name="Wait", mobile="+639170001098",
                               created_by_account=self.site.account)
        self.assertEqual(self.names(q="waiting77"), ["Wait"])

    def test_invite_email_matches(self):
        DistributorInvite.objects.filter(username="u1004").update(email="sid.invite@legacy.test")
        self.assertEqual(self.names(q="INVITE@LEGACY"), ["Sid"])

    def test_member_referral_username_and_email_match(self):
        Member.objects.filter(mobile="+639170001005").update(referral_username="EliRef")
        self.assertEqual(self.names(q="eliref"), ["Eli"])
        self.assertEqual(self.names(q="dee1006@buyer"), ["Dee"])

    def test_helper_is_a_lazy_q_and_none_when_guarded(self):  # the IN is evaluated in SQL, no Python list of numbers
        from apps.inbox import contact_main_group as groups
        from django.db.models import Q
        self.assertIsInstance(groups.mobiles_by_username_or_email(self.site, "dist"), Q)
        for q in (None, "", "a", "x" * 81, "+639170001003", "09170001003"):
            self.assertIsNone(groups.mobiles_by_username_or_email(self.site, q), q)

    def test_claimed_member_found_by_invite_username_when_the_invite_number_differs(self):
        DistributorInvite.objects.filter(username="u1003").update(username="Dist01", mobile="+639179990001")
        self.assertEqual(self.names(q="DIST01"), ["Dora"])

    def test_name_and_mobile_matching_stay(self):
        self.assertEqual(self.names(q="Dora"), ["Dora"])
        self.assertEqual(self.names(q="170001002"), ["Dan"])

    def test_combined_with_the_rank_and_kind_filters(self):
        DistributorInvite.objects.filter(username="u1003").update(username="dist01")
        self.assertEqual(self.names(q="dist01", rank="director"), ["Dora"])
        self.assertEqual(self.names(q="dist01", rank="diamond_ed"), [])
        self.assertEqual(self.names(q="dist01", kind="member"), [])

    def test_another_stores_username_never_matches(self):
        ben_site, ben_token = self.ben()
        self.person("Bob", "+639170002001", rank="director", site=ben_site)
        DistributorInvite.objects.filter(site=ben_site).update(username="bobonly")
        self.assertEqual(self.names(q="bobonly"), [])
        theirs = self.o("", host=BEN_HOST, token=ben_token, q="bobonly").json()
        self.assertEqual([r["first_name"] for r in theirs["results"]], ["Bob"])

    def test_the_dash_search_is_unchanged(self):
        DistributorInvite.objects.filter(username="u1003").update(username="dist01")
        self.assertEqual(self.dash_get("?q=dist01").json()["count"], 0)


class LegacyOwnerOnlyTests(OwnerContactsCase):
    """Coach Ed, 2026-12-06: the Legacy Distributor is only for the one allowed store (apps/members/legacy_access.py)."""

    def assert_closed(self, response, label):
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), label)

    ROUTES = (("members/distributors/", {}), ("members/distributors/add/", {"username": "zz1", "mobile": "09170000411"}),
              ("members/distributors/import/", {"text": LEGACY_CSV}), ("members/distributors/inv_x/rank/", {"rank": ""}),
              ("members/distributors/inv_x/edit/", {"first_name": "A", "mobile": "09170000412"}))

    def test_the_allowed_owner_keeps_every_route(self):
        self.assertEqual(self.o("members/distributors/").status_code, 200)
        self.assertEqual(self.o("members/distributors/add/", username="ok1", mobile="09170000412").status_code, 201)
        self.assertEqual(self.o("members/distributors/import/", text=LEGACY_CSV).status_code, 200)

    def test_another_stores_owner_gets_404_on_all_four_routes_and_the_flag_is_false(self):
        with override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID="site_someoneelse"):
            for tail, body in self.ROUTES:
                self.assert_closed(self.o(tail, **body), tail)
            me = self.client.post(BASE.replace("member/owner/", "member/") + "me/", {"host": HOST, "token": self.token},
                                  content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}")
            self.assertIs(me.json()["member"]["capabilities"]["legacy_distributor"], False)

    def test_the_allowed_owner_flag_is_true_and_a_buyer_is_refused(self):
        me = lambda token: self.client.post(BASE.replace("member/owner/", "member/") + "me/", {"host": HOST, "token": token},
                                            content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}")
        self.assertIs(me(self.token).json()["member"]["capabilities"]["legacy_distributor"], True)
        self.assertIs(me(self.buyer_token).json()["member"]["capabilities"]["legacy_distributor"], False)
        for tail, body in self.ROUTES:
            self.assert_closed(self.o(tail, token=self.buyer_token, **body), tail)

    def test_an_empty_setting_closes_the_tab_for_every_store(self):
        with override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID=""):
            self.assert_closed(self.o("members/distributors/"), "empty")
            self.assertEqual(self.get(f"/v1/sites/{self.site_id}/members/distributors/").status_code, 404)

    def test_the_dash_routes_of_another_site_are_404(self):
        with override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID="site_someoneelse"):
            base = f"/v1/sites/{self.site_id}/members/distributors/"
            self.assertEqual(self.get(base).status_code, 404)
            self.assertEqual(self.post(base, {"username": "zz1", "mobile": "09170000411"}).status_code, 404)
            self.assertEqual(self.post(base + "import/", {"text": LEGACY_CSV}).status_code, 404)
            self.assertEqual(self.post(base + "inv_x/rank/", {"rank": ""}).status_code, 404)
        self.assertEqual(self.get(f"/v1/sites/{self.site_id}/members/distributors/").status_code, 200)

    def test_the_default_is_the_sante_barley_store(self):
        from django.conf import settings

        from apps.members import legacy_access
        with override_settings():
            del settings.LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID
            with mock.patch.dict("os.environ", {}):
                os.environ.pop("LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID", None)
                self.assertEqual(legacy_access.allowed_site_public_id(), "site_1tqtmvvpn6ksqv3b8b16")
            with mock.patch.dict("os.environ", {"LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID": "site_envvalue"}):
                self.assertEqual(legacy_access.allowed_site_public_id(), "site_envvalue")


class LegacyPerAccountTests(OwnerContactsCase):
    """The gate is per account as well as per store: inside the allowed store only its owner gets in."""

    def assert_closed(self, response, label):
        self.assertEqual((response.status_code, response.json()), (404, NOT_FOUND), label)

    def me(self, token):
        return self.client.post(BASE.replace("member/owner/", "member/") + "me/", {"host": HOST, "token": token},
                                content_type="application/json", secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}")

    def other_member_token(self, kind):
        member = new_member(self.site, name=f"{kind} person", email=f"{kind}@buyer.test", membership_type=kind)
        if kind == "distributor":
            DistributorInvite.objects.create(site=self.site, username="dir1", mobile=member.mobile, rank="director",
                                             claimed_at=timezone.now(), claimed_member=member)
        return sessions.create_session(self.site, member)[1]

    def check_refused(self, token):
        before = DistributorInvite.objects.filter(site=self.site).count()
        self.assertIs(self.me(token).json()["member"]["capabilities"]["legacy_distributor"], False)
        invite = DistributorInvite.objects.create(site=self.site, username="target1", mobile="+639170000777")
        before += 1
        for tail, body in (("members/distributors/", {}),
                           ("members/distributors/add/", {"username": "zz9", "mobile": "09170000999"}),
                           ("members/distributors/import/", {"text": LEGACY_CSV}),
                           (f"members/distributors/{invite.public_id}/rank/", {"rank": "director"}),
                           (f"members/distributors/{invite.public_id}/edit/", {"first_name": "Hax", "mobile": "09170000998"})):
            self.assert_closed(self.o(tail, token=token, **body), tail)
        self.assertEqual(DistributorInvite.objects.filter(site=self.site).count(), before)
        invite.refresh_from_db()
        self.assertFalse(invite.rank)

    def test_a_plain_member_of_the_allowed_store_is_refused_and_nothing_is_written(self):
        self.check_refused(self.other_member_token("member"))

    def test_a_distributor_of_the_allowed_store_is_refused_and_nothing_is_written(self):
        self.check_refused(self.other_member_token("distributor"))

    def test_the_dash_routes_of_the_allowed_site_are_404_for_a_different_account(self):
        stranger = self.other_client()
        base = f"/v1/sites/{self.site_id}/members/distributors/"
        invite = DistributorInvite.objects.create(site=self.site, username="target2", mobile="+639170000778")
        before = DistributorInvite.objects.filter(site=self.site).count()
        for response in (self.get(base, client=stranger),
                         self.post(base, {"username": "zz9", "mobile": "09170000999"}, client=stranger),
                         self.post(base + "import/", {"text": LEGACY_CSV}, client=stranger),
                         self.post(f"{base}{invite.public_id}/rank/", {"rank": "director"}, client=stranger)):
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "not_found"))
        self.assertEqual(DistributorInvite.objects.filter(site=self.site).count(), before)
        self.assertEqual(self.get(base).status_code, 200)  # the site's own account still works


class SetInactiveTests(OwnerContactsCase):
    def test_the_linked_owner_sets_a_member_inactive_and_back_from_the_dashboard(self):
        from apps.members import sessions as member_sessions
        from apps.operators.models import OperatorAuditEntry
        response = self.o(f"members/{self.buyer.public_id}/inactive/")
        self.assertEqual((response.status_code, response.json()["inactive"]), (200, True), response.content)
        self.assertIsNone(member_sessions.find_session(self.site, self.buyer_token))
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.deactivated_by, self.site.account)
        self.assertEqual(self.o(f"members/{self.buyer.public_id}/reactivate/").json()["inactive"], False)
        self.assertEqual(sorted(OperatorAuditEntry.objects.filter(action__startswith="members_member_").values_list("action", flat=True)),
                         ["members_member_reactivated", "members_member_set_inactive"])
