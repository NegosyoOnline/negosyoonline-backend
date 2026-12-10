"""Email Marketing: audience "pick" (groups and contacts, as the bulk text's picker) for the immediate and the
scheduled bulk email, on the dash routes and the Santé Dashboard's owner routes. A Contact has no email: each is
matched to this store's Member with the same mobile. Every name and address is made up."""
from datetime import timedelta

from django.test import override_settings

from apps.inbox.models import Contact, ContactGroup
from apps.inbox.tests.base import inbox_on
from apps.notifications import email_bulk
from apps.notifications.models import EmailBulkBatch, EmailUnsubscribe
from apps.notifications.tests.test_email_bulk import OWNER_BASE, EmailCase, HOST, TEXT, SUBJECT, key
from apps.members import sessions
from apps.members.tests.test_owner_link import link
from apps.members.tests.test_owner_routes import new_member
from apps.storefront.tests.base import SECRET


@inbox_on
@override_settings(STORE_CONTACTS_ENABLED=True)
class PickCase(EmailCase):
    def setUp(self):
        super().setUp()
        # members[0..2] have emails m0..m2@buyer.test; each one's mobile is a contact in the group "Buyers"
        self.group = ContactGroup.objects.create(owner_kind="site", site=self.site, name="Buyers")
        self.contacts = [self.contact(self.site, m.mobile, f"Member {i}", self.group) for i, m in enumerate(self.members)]
        self.single = self.contact(self.site, "+639175550001", "Loner")  # in no group, and no Member has this mobile

    def contact(self, site, mobile, first, group=None):
        row = Contact.objects.create(
            owner_kind="site", site=site, first_name=first, mobile=mobile, created_by_account=self.account)
        if group:
            row.groups.add(group)
        return row

    def pick(self, groups=None, contacts=None, **extra):
        return {"audience": "pick", "groups": groups, "contacts": contacts, **extra}

    def preview(self, **body):
        return self.send("post", self.root + "preview/", body)


class PickAudienceTests(PickCase):
    def test_a_group_resolves_its_contacts_to_member_emails(self):
        body = self.preview(**self.pick(groups=[self.group.public_id])).json()
        self.assertEqual(body, {"audience": "pick", "size": 3, "left_out": {}, "sender_ready": True})

    def test_a_contact_with_no_member_is_no_email(self):
        body = self.preview(**self.pick(contacts=[self.single.public_id, self.contacts[0].public_id])).json()
        self.assertEqual((body["size"], body["left_out"]), (1, {"no_email": 1}))

    def test_a_member_without_a_valid_email_is_no_email(self):
        m = self.members[1]
        type(m).objects.filter(pk=m.pk).update(email="")
        bad = new_member(self.site, name="Bad", email="not-an-address")
        group = ContactGroup.objects.create(owner_kind="site", site=self.site, name="Odd")
        self.contact(self.site, bad.mobile, "Bad", group)
        body = self.preview(**self.pick(groups=[self.group.public_id, group.public_id])).json()
        self.assertEqual((body["size"], body["left_out"]), (2, {"no_email": 2}))

    def test_unsubscribed_and_bounced_are_still_left_out(self):
        EmailUnsubscribe.objects.create(site=self.site, email=self.members[0].email, reason="bounced")
        EmailUnsubscribe.objects.create(site=self.site, email=self.members[1].email, reason="unsubscribed")
        body = self.preview(**self.pick(groups=[self.group.public_id])).json()
        self.assertEqual((body["size"], body["left_out"]), (1, {"bounced": 1, "unsubscribed": 1}))

    def test_a_contact_in_a_group_and_picked_directly_counts_once(self):
        body = self.preview(**self.pick(groups=[self.group.public_id], contacts=[self.contacts[0].public_id])).json()
        self.assertEqual((body["size"], body["left_out"]), (3, {}))

    def test_all_is_unchanged(self):
        self.assertEqual(self.preview(audience="all").json(), {"audience": "all", "size": 3, "left_out": {}, "sender_ready": True})
        self.assertEqual(self.preview(audience="all", groups=["x"]).json()["size"], 3)  # picks are ignored for "all"

    def test_errors(self):
        for body in (
            {"audience": "pick"},  # nothing picked
            {"audience": "pick", "groups": []},
            {"audience": "pick", "groups": [self.group.public_id, "g_doesnotexist"]},
            {"audience": "pick", "contacts": ["c_doesnotexist"]},
            {"audience": "everyone"},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.code(self.preview(**body)), (400, "invalid_audience"))
        self.assertEqual(self.preview(audience="pick", groups="nope").status_code, 400)  # not a list

    def test_another_stores_groups_and_contacts_are_refused(self):
        theirs = ContactGroup.objects.create(owner_kind="site", site=self.ben_site, name="Theirs")
        ben_contact = self.contact(self.ben_site, "+639175550002", "Ben's", theirs)
        for body in (self.pick(groups=[theirs.public_id]), self.pick(contacts=[ben_contact.public_id]),
                     self.pick(groups=[self.group.public_id], contacts=[ben_contact.public_id])):
            with self.subTest(body=body):
                self.assertEqual(self.code(self.preview(**body)), (400, "invalid_audience"))
                self.assertEqual(self.code(self.create(**body)), (400, "invalid_audience"))
        self.assertEqual(EmailBulkBatch.objects.count(), 0)

    def test_a_member_of_another_store_with_the_same_mobile_is_not_used(self):
        theirs = new_member(self.ben_site, name="Other", email="other@buyer.test", mobile="+639175550001")
        self.assertTrue(theirs.pk)
        body = self.preview(**self.pick(contacts=[self.single.public_id])).json()
        self.assertEqual((body["size"], body["left_out"]), (0, {"no_email": 1}))

    def test_the_contact_list_switch_off_refuses_pick(self):
        with override_settings(STORE_CONTACTS_ENABLED=False):
            self.assertEqual(self.code(self.preview(**self.pick(groups=[self.group.public_id]))), (400, "invalid_audience"))


class PickSendTests(PickCase):
    def test_create_now_sends_to_the_matched_members_with_the_unsubscribe_headers(self):
        batch = self.make(**self.pick(contacts=[self.contacts[0].public_id, self.single.public_id]))
        self.assertEqual((batch.audience, batch.size, batch.left_out), ("pick", 1, {"no_email": 1}))
        self.assertEqual(batch.picked, {"groups": [], "contacts": [self.contacts[0].public_id, self.single.public_id]})
        self.assertEqual([r.email for r in batch.recipients.all()], [self.members[0].email])
        email_bulk.drain(batch.pk)
        from apps.notifications import email_transport as et
        self.assertEqual(len(et.outbox), 1)
        self.assertIn("List-Unsubscribe", str(et.outbox[0]))

    def test_the_batch_shows_the_audience_group_names_and_masked_contacts(self):
        out = self.create(**self.pick(groups=[self.group.public_id], contacts=[self.single.public_id])).json()
        self.assertEqual(out["audience"], "pick")
        self.assertEqual(out["groups"], [{"id": self.group.public_id, "name": "Buyers"}])
        (contact,) = out["contacts"]
        self.assertEqual((contact["id"], contact["first_name"]), (self.single.public_id, "Loner"))
        self.assertNotIn("+639175550001", str(out))
        listed = self.get(self.root).json()["items"][0]
        self.assertEqual(listed["groups"], out["groups"])
        self.assertEqual(self.get(f"{self.root}{out['id']}/").json()["contacts"], out["contacts"])
        all_batch = EmailBulkBatch.objects.get(public_id=out["id"])
        self.assertTrue(all_batch.picked)

    def test_all_batches_have_empty_picks_in_the_output(self):
        out = self.create().json()
        self.assertEqual((out["audience"], out["groups"], out["contacts"]), ("all", [], []))

    def test_a_scheduled_pick_is_stored_and_resolved_at_start(self):
        batch = self.make(**self.pick(groups=[self.group.public_id], scheduled_at=self.later()))
        self.assertEqual((batch.state, batch.audience, batch.size), ("scheduled", "pick", 3))
        self.assertEqual(batch.recipients.count(), 0)
        # the group changes before it starts: a new member joins it, one leaves
        fresh = new_member(self.site, name="Fresh", email="fresh@buyer.test")
        self.contact(self.site, fresh.mobile, "Fresh", self.group)
        self.contacts[0].groups.remove(self.group)
        due = batch.scheduled_at + timedelta(minutes=1)
        self.assertEqual(email_bulk.start_due(now=due), 1)
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.size), ("waiting", 3))
        self.assertEqual(sorted(r.email for r in batch.recipients.all()),
                         sorted([self.members[1].email, self.members[2].email, "fresh@buyer.test"]))

    def test_a_scheduled_pick_whose_group_is_gone_ends_empty(self):
        batch = self.make(**self.pick(groups=[self.group.public_id], scheduled_at=self.later()))
        self.group.delete()
        email_bulk.start_due(now=batch.scheduled_at + timedelta(minutes=1))
        batch.refresh_from_db()
        self.assertEqual((batch.state, batch.end_reason), ("ended", "empty_audience"))

    def test_update_can_change_the_audience(self):
        batch = self.make(scheduled_at=self.later())
        self.assertEqual(batch.audience, "all")
        url = f"{self.root}{batch.public_id}/update/"
        out = self.send("post", url, self.pick(contacts=[self.contacts[0].public_id])).json()
        self.assertEqual((out["audience"], out["size"], len(out["contacts"])), ("pick", 1, 1))
        # groups/contacts not sent are kept; a bare subject change keeps the pick
        out = self.send("post", url, {"subject": "Another"}).json()
        self.assertEqual((out["audience"], out["size"], out["subject"]), ("pick", 1, "Another"))
        out = self.send("post", url, {"groups": [self.group.public_id]}).json()
        self.assertEqual((out["size"], len(out["groups"]), len(out["contacts"])), (3, 1, 1))
        out = self.send("post", url, {"audience": "all"}).json()
        self.assertEqual((out["audience"], out["size"], out["groups"], out["contacts"]), ("all", 3, [], []))
        batch.refresh_from_db()
        self.assertEqual(batch.picked, {})

    def test_update_refuses_another_stores_ids(self):
        batch = self.make(scheduled_at=self.later())
        theirs = ContactGroup.objects.create(owner_kind="site", site=self.ben_site, name="Theirs")
        response = self.send("post", f"{self.root}{batch.public_id}/update/", self.pick(groups=[theirs.public_id]))
        self.assertEqual(self.code(response), (400, "invalid_audience"))
        batch.refresh_from_db()
        self.assertEqual(batch.audience, "all")

    def test_nobody_matched_is_empty_audience(self):
        self.assertEqual(self.code(self.create(**self.pick(contacts=[self.single.public_id]))), (409, "empty_audience"))
        self.assertEqual(self.code(self.create(**self.pick(contacts=[self.single.public_id], scheduled_at=self.later()))),
                         (409, "empty_audience"))


class OwnerRoutePickTests(PickCase):
    def setUp(self):
        super().setUp()
        owner = new_member(self.site, name="Olive Owner", email="olive@buyer.test")
        link(self.site, owner)
        self.token = sessions.create_session(self.site, owner)[1]

    def o(self, tail, **fields):
        body = {"host": HOST, "token": self.token, **fields}
        return self.client.post(OWNER_BASE + tail, body, content_type="application/json", secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def test_preview_create_and_update_take_groups_and_contacts(self):
        pick = self.pick(groups=[self.group.public_id])
        self.assertEqual(self.o("preview/", **pick).json()["size"], 3)
        created = self.o("create/", subject=SUBJECT, text=TEXT, idempotency_key=key(9), scheduled_at=self.later(), **pick)
        self.assertEqual(created.status_code, 201, created.content)
        out = created.json()
        self.assertEqual((out["audience"], out["groups"][0]["name"]), ("pick", "Buyers"))
        updated = self.o(f"{out['id']}/update/", audience="pick", contacts=[self.single.public_id]).json()
        self.assertEqual((updated["size"], len(updated["contacts"])), (3, 1))  # the group's 3; the loner has no email
        theirs = ContactGroup.objects.create(owner_kind="site", site=self.ben_site, name="Theirs")
        response = self.o("preview/", **self.pick(groups=[theirs.public_id]))
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (400, "invalid_audience"))
