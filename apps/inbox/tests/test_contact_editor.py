"""CONTACT-PANEL-EDIT (z8uq9mtbwh): the one contact editor saves every detail of a person in one request, for the store owner on the
dash routes. Every name and number is made up."""
from apps.inbox.models import Contact
from apps.inbox.tests.test_contact_main_group import MainGroupCase, members_on
from apps.inbox.tests import test_auto_groups as auto
from apps.members.models import DistributorInvite, Member
from apps.operators.models import OperatorAuditEntry


@members_on
@auto.on
class EditorCase(MainGroupCase):
    def upline_people(self):
        sponsor_invite = self.legacy(rank="gold_ed")[1]
        diamond_invite = self.legacy(rank="diamond_ed")[1]
        return sponsor_invite, diamond_invite


class OneSaveTests(EditorCase):
    def test_every_detail_is_saved_in_one_request(self):
        contact, invite, member = self.legacy(rank="director")
        sponsor, diamond = self.upline_people()
        group = self.group("Regulars")
        response = self.save(contact, {
            "first_name": "Pia Maria", "last_name": "Reyes", "mobile": "+639170001234", "groups": [group["id"]],
            "username": "piamaria", "main_group": "member", "sponsor_username": sponsor.username,
            "diamond_username": diamond.username, "reason": "ordered by the owner",
        })
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body["first_name"], body["last_name"], body["mobile"]), ("Pia Maria", "Reyes", "+639170001234"))
        self.assertEqual(body["mobile_masked"].count("*") > 0, True)
        self.assertEqual([g["name"] for g in body["groups"]], ["Regulars"])
        contact.refresh_from_db()
        invite.refresh_from_db()
        member.refresh_from_db()
        self.assertEqual((contact.first_name, contact.mobile), ("Pia Maria", "+639170001234"))
        self.assertEqual((invite.membership_type, invite.rank), ("member", None))
        self.assertEqual((invite.username, member.referral_username), ("piamaria", "piamaria"))
        self.assertEqual((invite.sponsor_username, invite.diamond_username), (sponsor.username, diamond.username))
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_upline_changed").count(), 2)
        # the answer carries the person's block as the editor reads it (the block follows the number the contact had)
        self.assertIn("main_group", body)

    def test_a_form_that_sends_every_value_unchanged_saves_cleanly(self):
        contact, invite, member = self.legacy(rank="gold_ed")
        block = self.detail(contact)
        response = self.save(contact, {
            "first_name": "Pia", "main_group": block["kind"], "username": block["username"],
            "sponsor_username": block["upline"]["sponsor_username"], "diamond_username": block["upline"]["diamond_username"],
        })
        self.assertEqual(response.status_code, 200, response.content)
        invite.refresh_from_db()
        self.assertEqual((invite.membership_type, invite.rank), ("distributor", "gold_ed"))  # the rank stays
        self.assertFalse(OperatorAuditEntry.objects.filter(action__in=(
            "members_upline_changed", "members_distributor_main_group_changed")).exists())

    def test_an_unclaimed_legacy_person_username_is_saved_on_the_invite(self):
        contact, invite, _ = self.legacy(rank="director", claimed=False)
        self.assertEqual(self.detail(contact)["username"], invite.username)
        response = self.save(contact, {"username": "newname", "main_group": "affiliate"})
        self.assertEqual(response.status_code, 200, response.content)
        invite.refresh_from_db()
        self.assertEqual((invite.username, invite.membership_type, invite.rank), ("newname", "affiliate", None))
        self.assertEqual(self.detail(contact)["kind"], "affiliate")

    def test_every_field_error_comes_back_together_and_nothing_is_saved(self):
        contact, invite, member = self.legacy(rank="director")
        before = contact.mobile
        response = self.save(contact, {
            "first_name": "Changed", "mobile": "not a number", "main_group": "king", "sponsor_username": "nobody-here",
        })
        self.assertEqual(response.status_code, 400)
        fields = response.json()["error"]["fields"]
        self.assertEqual(set(fields), {"mobile", "main_group", "sponsor_username"})
        contact.refresh_from_db()
        invite.refresh_from_db()
        self.assertEqual((contact.first_name, contact.mobile, invite.rank), ("Pia", before, "director"))

    def test_a_taken_username_is_an_inline_error_on_username(self):
        contact, _, _ = self.legacy(rank="director")
        other = self.legacy(rank="director")[1]
        response = self.save(contact, {"first_name": "Zed", "username": other.username})
        self.assertEqual(response.status_code, 400)
        self.assertIn("username", response.json()["error"]["fields"])
        contact.refresh_from_db()
        self.assertEqual(contact.first_name, "Pia")

    def test_a_plain_contact_refuses_person_fields_but_saves_name_fields(self):
        contact = self.contact_of("+639170009111")
        self.assertEqual(self.save(contact, {"first_name": "Ana", "main_group": "member"}).status_code, 400)
        self.assertEqual(self.save(contact, {"first_name": "Ana", "username": "x1y2"}).status_code, 400)
        contact.refresh_from_db()
        self.assertEqual(contact.first_name, "Pia")
        self.assertEqual(self.save(contact, {"first_name": "Ana", "last_name": "Cruz"}).status_code, 200)

    def test_another_stores_contact_is_404(self):
        _, ben_base, ben_site = self.ben_site()
        theirs = self.contact_of("+639170009112", site=ben_site)
        self.assertEqual(self.save(theirs, {"username": "hijack"}).status_code, 404)


class SaveAsContactTests(EditorCase):
    def test_save_as_contact_takes_the_same_fields_and_answers_the_full_number(self):
        invite = DistributorInvite.objects.create(site=self.site, username="walkin", mobile="+639170009120", rank="director")
        response = self.post(self.base, {"first_name": "Walk", "last_name": "In", "mobile": "09170009120",
                                         "main_group": "member", "username": "walkin2"})
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body["mobile"], body["main_group"]["kind"]), ("+639170009120", "member"))
        invite.refresh_from_db()
        self.assertEqual((invite.username, invite.membership_type, invite.rank), ("walkin2", "member", None))
        self.assertTrue(Contact.objects.filter(mobile="+639170009120", site=self.site).exists())

    def test_a_refused_extra_creates_no_contact(self):
        response = self.post(self.base, {"first_name": "Walk", "mobile": "09170009121", "main_group": "member"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("main_group", response.json()["error"]["fields"])
        self.assertFalse(Contact.objects.filter(mobile="+639170009121").exists())

    def test_plain_save_as_contact(self):
        response = self.post(self.base, {"first_name": "Walk", "mobile": "09170009122"})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["mobile"], "+639170009122")
