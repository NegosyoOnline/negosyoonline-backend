"""The owner moves a person's Sponsor and Diamond (ClickUp z8uq9mtbrq): the service rules, the audit entry, the cards and the
owner routes. Every name and number is made up."""
from django.db import connection
from django.utils import timezone
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from apps.common.errors import ApiError
from apps.inquiries.tests.base import switched_on
from apps.members import sessions, upline
from apps.members.models import DistributorInvite, Member
from apps.members.tests.test_owner_contacts import BASE, HOST
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import new_member
from apps.operators.models import OperatorAuditEntry
from apps.pack.tests.owner_base import OwnerTestCase
from apps.pack.tests.test_registered_notice import RegistrationBase, make_registration
from apps.storefront.tests.base import SECRET

_n = [0]


def person(site, username, name, *, rank=None, claimed=True, sponsor="", diamond="", **member_fields):
    """A Legacy invite, claimed by a Member unless claimed=False. Returns (invite, member or None)."""
    _n[0] += 1
    mobile = f"+6395600{_n[0]:05d}"
    member = None
    if claimed:
        member = Member.objects.create(site=site, full_name=name, mobile=mobile, email=f"u{_n[0]}@b.test", mobile_state="verified",
                                       email_state="verified", referral_username=username, **member_fields)
    invite = DistributorInvite.objects.create(site=site, username=username, mobile=mobile, full_name=name, rank=rank,
                                              sponsor_username=sponsor, diamond_username=diamond, claimed_member=member)
    return invite, member


def plain(site, username, name, **fields):
    _n[0] += 1
    return Member.objects.create(site=site, full_name=name, mobile=f"+6395700{_n[0]:05d}", email=f"p{_n[0]}@b.test",
                                 mobile_state="verified", email_state="verified", referral_username=username, **fields)


class UplineServiceTests(RegistrationBase):
    def fail(self, *args, **kw):
        with self.assertRaises(ApiError) as ctx:
            upline.set_upline(self.site, *args, **kw)
        self.assertEqual(ctx.exception.status, 400)
        return ctx.exception.fields["username"][0]

    def audits(self):
        return OperatorAuditEntry.objects.filter(action="members_upline_changed")

    def test_member_without_invite_sponsor_set_and_cleared_with_audit(self):
        a, b = plain(self.site, "alpha", "Al Pha"), plain(self.site, "bravo", "Bra Vo")
        out = upline.set_upline(self.site, "sponsor", "BRAVO", member_id=a.public_id, reason="moved", via="(Santé Dashboard)")
        a.refresh_from_db()
        self.assertEqual(a.referred_by_id, b.pk)
        self.assertEqual((out["sponsor_username"], out["sponsor_name"]), ("bravo", "Bra Vo"))
        entry = self.audits().get()
        self.assertEqual((entry.reason, entry.target_id), ("moved", a.public_id))
        self.assertEqual(entry.detail, {"site": self.site.public_id, "field": "sponsor", "old": "", "new": "bravo", "via": "(Santé Dashboard)"})
        self.assertNotIn(a.mobile, str(entry.detail) + entry.reason)
        out = upline.set_upline(self.site, "sponsor", "", member_id=a.public_id)
        a.refresh_from_db()
        self.assertIsNone(a.referred_by_id)
        self.assertEqual(out["sponsor_username"], "")
        self.assertEqual(self.audits().count(), 2)

    def test_self_is_refused(self):
        a = plain(self.site, "alpha", "Al Pha")
        self.assertIn("own sponsor", self.fail("sponsor", "alpha", member_id=a.public_id))
        invite, _ = person(self.site, "inv1", "Inv One", rank="diamond_ed")
        self.assertIn("own Diamond", self.fail("diamond", "INV1", invite_id=invite.public_id))
        self.assertEqual(self.audits().count(), 0)

    def test_unchanged_is_refused(self):
        a, b = plain(self.site, "alpha", "Al Pha"), plain(self.site, "bravo", "Bra Vo", )
        a.referred_by = b
        a.save()
        self.assertEqual(self.fail("sponsor", "bravo", member_id=a.public_id), "Nothing was changed.")
        self.assertEqual(self.fail("sponsor", "", member_id=b.public_id), "Nothing was changed.")
        self.assertEqual(self.audits().count(), 0)

    def test_cycle_is_refused(self):
        a, b, c = (plain(self.site, n, n.title()) for n in ("aaa", "bbb", "ccc"))
        b.referred_by, c.referred_by = a, b
        b.save(), c.save()
        self.assertIn("above their own sponsor", self.fail("sponsor", "ccc", member_id=a.public_id))
        self.assertIn("above their own sponsor", self.fail("sponsor", "bbb", member_id=a.public_id))
        upline.set_upline(self.site, "sponsor", "aaa", member_id=c.public_id)  # a plain move up the line is fine
        self.assertEqual(self.audits().count(), 1)

    def test_cycle_through_invite_text_is_refused(self):
        top, _ = person(self.site, "top", "Top Dog", claimed=False)
        low, _ = person(self.site, "low", "Low Dog", claimed=False, sponsor="top")
        self.assertIn("above their own sponsor", self.fail("sponsor", "low", invite_id=top.public_id))

    def test_diamond_must_be_a_diamond_ed(self):
        a = plain(self.site, "alpha", "Al Pha")
        person(self.site, "dir", "Dir One", rank="director")
        person(self.site, "dia", "Dia Mond", rank="diamond_ed", claimed=False)
        plain(self.site, "plainbob", "Plain Bob")
        self.assertEqual(self.fail("diamond", "dir", member_id=a.public_id), "The Diamond must be a Diamond ED.")
        self.assertEqual(self.fail("diamond", "plainbob", member_id=a.public_id), "The Diamond must be a Diamond ED.")
        out = upline.set_upline(self.site, "diamond", "DIA", member_id=a.public_id)  # an unclaimed Legacy Diamond ED is allowed
        a.refresh_from_db()
        self.assertEqual((a.diamond_username, out["diamond_name"]), ("dia", "Dia Mond"))
        self.assertEqual(self.fail("diamond", "dia", member_id=a.public_id), "Nothing was changed.")
        upline.set_upline(self.site, "diamond", "", member_id=a.public_id)
        a.refresh_from_db()
        self.assertEqual(a.diamond_username, "")

    def test_another_store_and_unknown_username_are_refused(self):
        _, other, *_ = self.other_site()
        plain(other, "elsewhere", "Else Where")
        DistributorInvite.objects.create(site=other, username="elseinv", mobile="+639170007777", rank="diamond_ed")
        a = plain(self.site, "alpha", "Al Pha")
        for field in ("sponsor", "diamond"):
            for name in ("elsewhere", "elseinv", "ghost"):
                self.assertIn("No member or distributor", self.fail(field, name, member_id=a.public_id))
        foreign = plain(other, "fx", "Fx")
        with self.assertRaises(ApiError) as ctx:
            upline.set_upline(self.site, "sponsor", "alpha", member_id=foreign.public_id)
        self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(ApiError) as ctx:
            upline.set_upline(self.site, "sponsor", "alpha", invite_id="inv_nope")
        self.assertEqual(ctx.exception.status, 404)

    def test_reason_over_200_is_refused(self):
        a, b = plain(self.site, "alpha", "Al Pha"), plain(self.site, "bravo", "Bra Vo")
        with self.assertRaises(ApiError) as ctx:
            upline.set_upline(self.site, "sponsor", "bravo", member_id=a.public_id, reason="x" * 201)
        self.assertIn("reason", ctx.exception.fields)
        upline.set_upline(self.site, "sponsor", "bravo", member_id=a.public_id, reason="x" * 200)

    def test_the_derived_diamond_is_what_the_editor_shows_and_the_no_op_check_uses_it(self):
        person(self.site, "dia", "Dia Mond", rank="diamond_ed", claimed=False)
        person(self.site, "dia2", "Dia Two", rank="diamond_ed", claimed=False)
        sp_inv, sp = person(self.site, "spon", "Spon Sor", diamond="dia")
        kid = plain(self.site, "kid", "Kid One", referred_by=sp)
        shown = upline.read(self.site, kid, None)
        self.assertEqual((shown["sponsor_username"], shown["diamond_username"], shown["diamond_name"]), ("spon", "dia", "Dia Mond"))
        self.assertEqual(self.fail("diamond", "dia", member_id=kid.public_id), "Nothing was changed.")
        self.assertEqual(self.fail("diamond", "", member_id=kid.public_id), "Nothing was changed.")
        upline.set_upline(self.site, "diamond", "dia2", member_id=kid.public_id)
        kid.refresh_from_db()
        self.assertEqual(kid.diamond_username, "dia2")
        self.assertEqual(upline.read(self.site, kid, None)["diamond_name"], "Dia Two")
        self.assertEqual(self.audits().get().detail["old"], "dia")
        dsp_inv, dsp = person(self.site, "dsp", "Dee Sponsor", rank="diamond_ed")
        kid2 = plain(self.site, "kid2", "Kid Two", referred_by=dsp)  # the sponsor is a Diamond ED: the sponsor is the Diamond
        self.assertEqual(upline.read(self.site, kid2, None)["diamond_username"], "dsp")
        self.assertEqual(self.fail("diamond", "dsp", member_id=kid2.public_id), "Nothing was changed.")

    def test_claimed_invite_person_writes_invite_and_member(self):
        sponsor_inv, sponsor = person(self.site, "spon", "Spon Sor")
        dia_inv, _ = person(self.site, "dia", "Dia Mond", rank="diamond_ed", claimed=False)
        inv, member = person(self.site, "kid", "Kid One")
        upline.set_upline(self.site, "sponsor", "SPON", invite_id=inv.public_id)
        upline.set_upline(self.site, "diamond", "dia", member_id=member.public_id)
        inv.refresh_from_db(), member.refresh_from_db()
        self.assertEqual((inv.sponsor_username, member.referred_by_id), ("spon", sponsor.pk))
        self.assertEqual((inv.diamond_username, member.diamond_username), ("dia", "dia"))

    def test_claimed_invite_sponsor_must_be_a_member(self):
        person(self.site, "waiting", "Wait Ing", claimed=False)
        inv, member = person(self.site, "kid", "Kid One")
        self.assertIn("not claimed", self.fail("sponsor", "waiting", invite_id=inv.public_id))
        member.refresh_from_db()
        self.assertIsNone(member.referred_by_id)

    def test_unclaimed_person_sets_invite_text_only(self):
        person(self.site, "waiting", "Wait Ing", claimed=False)
        inv, _ = person(self.site, "pending", "Pen Ding", claimed=False)
        upline.set_upline(self.site, "sponsor", "waiting", invite_id=inv.public_id)
        inv.refresh_from_db()
        self.assertEqual(inv.sponsor_username, "waiting")
        self.assertEqual(self.audits().get().target_type, "invite")

    def test_orders_and_the_card_diamond(self):
        reg = make_registration(self.site)
        member, order = reg.member, reg.pack_order
        old_sponsor = plain(self.site, "oldsp", "Old Sponsor")
        order.referred_by = old_sponsor
        order.save(update_fields=["referred_by"])
        member.referred_by = old_sponsor
        member.save(update_fields=["referred_by"])
        new_sponsor = plain(self.site, "newsp", "New Sponsor")
        person(self.site, "dia", "Dia Mond", rank="diamond_ed", claimed=False)
        upline.set_upline(self.site, "sponsor", "newsp", member_id=member.public_id)
        upline.set_upline(self.site, "diamond", "dia", member_id=member.public_id)
        order.refresh_from_db()
        self.assertEqual(order.referred_by_id, old_sponsor.pk)  # past orders keep their own referrer
        card = next(r for r in self.listed() if r["id"] == member.public_id)
        self.assertEqual((card["sponsor_username"], card["diamond_username"], card["diamond_name"]), ("newsp", "dia", "Dia Mond"))
        self.assertEqual(new_sponsor.referrals.count(), 1)

    def test_card_diamond_beats_the_derived_one_without_more_queries_per_row(self):
        sponsor_inv, sponsor = person(self.site, "spon", "Spon Sor", rank="diamond_ed")
        person(self.site, "dia", "Dia Mond", rank="diamond_ed", claimed=False)

        def count(n):
            for _ in range(n):
                reg = make_registration(self.site)
                reg.member.referred_by, reg.member.diamond_username = sponsor, "dia"
                reg.member.save()
            with CaptureQueriesContext(connection) as ctx:
                rows = self.listed()
            self.assertTrue(all(r["diamond_username"] == "dia" for r in rows))
            return len(ctx)

        first = count(1)
        self.assertEqual(count(3), first)


@switched_on
@override_settings(STORE_CONTACTS_ENABLED=True, BILLING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True,
                   STOREFRONT_SERVER_SECRET=SECRET, SMS_GATEWAY_ENABLED=False)
class UplineRouteTests(OwnerTestCase):
    def setUp(self):
        super().setUp()
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]

    def o(self, tail, token=None, **fields):
        body = {"host": HOST, "token": self.token if token is None else token, **fields}
        return self.client.post(BASE + "contacts/" + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def test_set_and_clear_through_the_route_with_the_dashboard_label(self):
        a, b = plain(self.site, "alpha", "Al Pha"), plain(self.site, "bravo", "Bra Vo")
        r = self.o("upline/", member_id=a.public_id, field="sponsor", username="bravo", reason="r")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"sponsor_username": "bravo", "sponsor_name": "Bra Vo", "diamond_username": "", "diamond_name": None})
        entry = OperatorAuditEntry.objects.get(action="members_upline_changed")
        self.assertEqual(entry.detail["via"], "(Santé Dashboard)")
        again = self.o("upline/", member_id=a.public_id, field="sponsor", username="bravo")
        self.assertEqual((again.status_code, again.json()["error"]["fields"]["username"]), (400, ["Nothing was changed."]))
        self.assertEqual(self.o("upline/", member_id=a.public_id, field="sponsor", username="").status_code, 200)

    def test_errors_and_unknown_keys(self):
        a = plain(self.site, "alpha", "Al Pha")
        r = self.o("upline/", member_id=a.public_id, field="sponsor", username="alpha")
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(self.o("upline/", member_id=a.public_id, field="sponsor", username="x", extra=1).status_code, 400)
        self.assertEqual(self.o("upline/", member_id="mem_nope", field="sponsor", username="x").status_code, 404)
        self.assertEqual(self.o("upline/", invite_id="inv_nope", field="sponsor", username="x").status_code, 404)

    def test_gate_answers_404_for_a_non_owner(self):
        a = plain(self.site, "alpha", "Al Pha")
        plain(self.site, "bravo", "Bra Vo")
        for tail, extra in (("upline/", {"username": "bravo"}), ("upline/candidates/", {"q": "bra"})):
            r = self.o(tail, token=self.buyer_token, member_id=a.public_id, field="sponsor", **extra)
            self.assertEqual(r.status_code, 404, tail)
        a.refresh_from_db()
        self.assertIsNone(a.referred_by_id)

    def test_candidates(self):
        a = plain(self.site, "alpha", "Al Pha")
        plain(self.site, "bravo", "Bra Vo")
        person(self.site, "dia", "Dia Mond", rank="diamond_ed", claimed=False)
        person(self.site, "dirx", "Dir X", rank="director")
        person(self.site, "waiting", "Wait Ing", claimed=False)
        _, other, *_ = self.other_site()
        plain(other, "braelse", "Bra Else")
        r = self.o("upline/candidates/", member_id=a.public_id, field="sponsor", q="")
        names = {x["username"] for x in r.json()["results"]}
        self.assertTrue({"bravo", "dirx"} <= names)
        self.assertNotIn("alpha", names)  # never the person
        self.assertNotIn("braelse", names)  # never another store
        self.assertNotIn("waiting", names)  # a member's sponsor needs an account
        found = self.o("upline/candidates/", member_id=a.public_id, field="sponsor", q="BRA").json()["results"]
        self.assertEqual(found, [{"username": "bravo", "name": "Bra Vo", "rank_label": "Member"}])
        diamonds = self.o("upline/candidates/", member_id=a.public_id, field="diamond", q="").json()["results"]
        self.assertEqual(diamonds, [{"username": "dia", "name": "Dia Mond", "rank_label": "Diamond ED"}])
        unclaimed = person(self.site, "pend", "Pen Ding", claimed=False)[0]
        self.assertIn("waiting", {x["username"] for x in self.o("upline/candidates/", invite_id=unclaimed.public_id, field="sponsor", q="").json()["results"]})

    def test_candidates_capped_at_twenty(self):
        a = plain(self.site, "alpha", "Al Pha")
        for i in range(25):
            plain(self.site, f"cand{i}", f"Cand {i}")
        self.assertEqual(len(self.o("upline/candidates/", member_id=a.public_id, field="sponsor", q="cand").json()["results"]), 20)

    def test_detail_main_group_carries_upline(self):
        from apps.inbox.models import Contact
        from apps.inbox import contact_main_group

        person(self.site, "dia", "Dia Mond", rank="diamond_ed", claimed=False)
        sp_inv, sp = person(self.site, "spon", "Spon Sor")
        inv, member = person(self.site, "kid", "Kid One", sponsor="spon", diamond="dia")

        class Scope:
            is_site, site = True, self.site

        block = contact_main_group.main_group(Scope, member.mobile)
        self.assertEqual(block["upline"], {"sponsor_username": "spon", "sponsor_name": "Spon Sor",
                                           "diamond_username": "dia", "diamond_name": "Dia Mond"})
        pb = plain(self.site, "pb", "Plain Bee", diamond_username="dia")
        self.assertEqual(upline.read(self.site, pb, None)["diamond_name"], "Dia Mond")


@switched_on
@override_settings(STORE_CONTACTS_ENABLED=True, BILLING_ENABLED=True, MEMBERS_ENABLED=True, STOREFRONT_ENABLED=True,
                   STOREFRONT_SERVER_SECRET=SECRET, SMS_GATEWAY_ENABLED=False)
class OneSaveRouteTests(OwnerTestCase):
    """CONTACT-PANEL-EDIT (z8uq9mtbwh): the Santé owner proxy saves every detail of a contact in one call, and Save as contact
    takes the same fields."""

    def setUp(self):
        super().setUp()
        self.owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        self.buyer = new_member(self.site, name="Bea Buyer", email="bea@buyer.test")
        link(self.site, self.owner)
        self.token = sessions.create_session(self.site, self.owner)[1]
        self.buyer_token = sessions.create_session(self.site, self.buyer)[1]

    o = UplineRouteTests.o

    def make_contact(self, mobile, first="Pia"):
        from apps.inbox.models import Contact
        return Contact.objects.create(owner_kind="site", site=self.site, first_name=first, mobile=mobile,
                                      created_by_account=self.site.account)

    def test_the_whole_editor_saves_in_one_call_with_the_dashboard_label(self):
        invite, member = person(self.site, "pia1", "Pia One", rank="director")
        DistributorInvite.objects.filter(pk=invite.pk).update(claimed_at=timezone.now())  # a claim sets both
        sponsor, _ = person(self.site, "spon1", "Spon One", rank="gold_ed")
        diamond, _ = person(self.site, "dia1", "Dia One", rank="diamond_ed")
        contact = self.make_contact(member.mobile)
        r = self.o(f"{contact.public_id}/update/", first_name="Pia Maria", last_name="Reyes", mobile="+639170007777",
                   username="pia2", main_group="member", sponsor_username="spon1", diamond_username="dia1", reason="r")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual((body["first_name"], body["mobile"]), ("Pia Maria", "+639170007777"))
        invite.refresh_from_db()
        member.refresh_from_db()
        self.assertEqual((invite.username, member.referral_username, invite.membership_type, invite.rank),
                         ("pia2", "pia2", "member", None))
        self.assertEqual((invite.sponsor_username, invite.diamond_username), ("spon1", "dia1"))
        self.assertEqual({e.detail["via"] for e in OperatorAuditEntry.objects.filter(action="members_upline_changed")},
                         {"(Santé Dashboard)"})

    def test_field_errors_come_back_together_and_nothing_is_saved(self):
        invite, member = person(self.site, "pia1", "Pia One", rank="director")
        contact = self.make_contact(member.mobile)
        r = self.o(f"{contact.public_id}/update/", first_name="Changed", main_group="director", sponsor_username="ghost")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(set(r.json()["error"]["fields"]), {"main_group", "sponsor_username"})
        contact.refresh_from_db()
        self.assertEqual(contact.first_name, "Pia")

    def test_save_as_contact_takes_the_same_fields_and_a_non_owner_is_404(self):
        invite, member = person(self.site, "walk1", "Walk One", rank="director", claimed=False)
        r = self.o("add/", first_name="Walk", last_name="One", mobile=invite.mobile, main_group="affiliate")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["mobile"], r.json()["main_group"]["kind"]), (invite.mobile, "affiliate"))
        self.assertEqual(self.o("add/", token=self.buyer_token, first_name="X", mobile="09170007778").status_code, 404)
