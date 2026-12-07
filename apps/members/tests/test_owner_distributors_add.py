"""The owner's add-one and CSV upload of distributors, sponsor and diamond names (ClickUp z8uq9mn1t8, OWN-1 fix round),
and the row edit PATCH (LEGACY-DIST-EDIT / TABLE-REWORK / CLAIMED-FIELDS: all seven fields, the username cascade, the
claimed-row handle move and mobile refusal)."""
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from apps.members.models import DistributorInvite, Member
from apps.operators.models import OperatorAuditEntry
from apps.members.tests.test_owner_distributors import DistributorListCase

FULL = {"username": "Anna01", "mobile": "0917 000 0001", "first_name": "Anna", "last_name": "Cruz",
        "type": "Member", "rank": "Gold ED", "sponsor_username": "boss", "diamond_username": "dia1"}
NEW_HEADER = "username,mobile,first_name,last_name,type,rank,sponsor_username,diamond_username\n"


class AddCase(DistributorListCase):
    def add_url(self, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/members/distributors/"

    def import_url(self, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/members/distributors/import/"

    def audits(self, action):
        return OperatorAuditEntry.objects.filter(action=action).count()

    def upload(self, text, **kw):
        return self.post(self.import_url(), {"text": text}, **kw)


class AddTests(AddCase):
    def test_add_returns_the_row_and_audits_once(self):
        response = self.post(self.add_url(), FULL)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        row = response.json()
        self.assertEqual((row["username"], row["name"], row["membership_type"], row["rank"], row["sponsor_username"],
                          row["diamond_username"]), ("Anna01", "Anna Cruz", "member", "gold_ed", "boss", "dia1"))
        self.assertEqual(row["mobile_masked"], "+63917***0001")
        self.assertEqual((row["sponsor_name"], row["diamond_name"]), (None, None))
        invite = DistributorInvite.objects.get(public_id=row["invite_id"])
        self.assertEqual((invite.site, invite.mobile, invite.membership_type), (self.site, "+639170000001", "member"))
        self.assertEqual(self.audits("members_distributor_added"), 1)

    def test_blank_type_and_rank_default_to_distributor_and_none(self):
        row = self.post(self.add_url(), {"username": "x1", "mobile": "09170000002"}).json()
        self.assertEqual((row["membership_type"], row["rank"]), ("distributor", None))

    def test_duplicate_username_and_mobile_are_field_errors(self):
        self.post(self.add_url(), FULL)
        body = self.error(self.post(self.add_url(), {**FULL, "username": "ANNA01", "mobile": "09179990000"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["username"], ["This username is already in your list."])
        body = self.error(self.post(self.add_url(), {**FULL, "username": "other"}), 400, "invalid_request")
        self.assertIn("mobile", body["fields"])
        self.assertEqual(DistributorInvite.objects.count(), 1)
        self.assertEqual(self.audits("members_distributor_added"), 1)

    def test_add_on_a_claimed_username_is_refused_and_changes_nothing(self):
        member = Member.objects.create(site=self.site, full_name="Mia", mobile="+639170000009", email="m@x.test",
                                       membership_type="distributor")
        invite = DistributorInvite.objects.create(site=self.site, username="mia", mobile="+639170000009", full_name="Mia",
                                                  claimed_at=timezone.now(), claimed_member=member)
        body = self.error(self.post(self.add_url(), {**FULL, "username": "MIA", "mobile": "09179990001"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["username"], ["Already claimed by the distributor; not changed."])
        invite.refresh_from_db(); member.refresh_from_db()
        self.assertEqual((invite.full_name, invite.rank, invite.sponsor_username, invite.diamond_username, invite.membership_type, invite.mobile),
                         ("Mia", None, "", "", "distributor", "+639170000009"))
        self.assertEqual((member.full_name, member.membership_type), ("Mia", "distributor"))
        self.assertEqual(self.audits("members_distributor_added"), 0)

    def test_bad_mobile_rank_type_and_missing_username(self):
        for change, field in (({"mobile": "123"}, "mobile"), ({"rank": "king"}, "rank"), ({"type": "boss"}, "type"),
                              ({"username": ""}, "username")):
            body = self.error(self.post(self.add_url(), {**FULL, **change}), 400, "invalid_request")
            self.assertIn(field, body["fields"], change)
        self.assertEqual(DistributorInvite.objects.count(), 0)

    def test_gates(self):
        self.error(self.post(self.add_url(), FULL, client=self.ben), 404, "not_found")
        self.error(self.post(self.add_url(self.ben_site_id), FULL), 404, "not_found")
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.post(self.add_url(), FULL), 404, "not_found")
            self.error(self.upload("a"), 404, "not_found")
        self.client.cookies.clear()
        self.assertEqual(self.post(self.add_url(), FULL).status_code, 401)
        self.assertEqual(self.upload("a").status_code, 401)
        self.assertEqual(DistributorInvite.objects.count(), 0)


class NamesTests(AddCase):
    def test_sponsor_and_diamond_names_resolve_case_insensitively_else_null(self):
        DistributorInvite.objects.create(site=self.site, username="Boss", mobile="+639170000010", full_name="Big Boss")
        DistributorInvite.objects.create(site=self.ben_site, username="dia1", mobile="+639170000011", full_name="Ben Diamond")
        self.post(self.add_url(), FULL)  # sponsor "boss" resolves; diamond "dia1" exists only on the other site
        rows = {r["username"]: r for r in self.data()["distributors"]}
        self.assertEqual((rows["Anna01"]["sponsor_name"], rows["Anna01"]["diamond_name"]), ("Big Boss", None))
        self.assertEqual(rows["Anna01"]["diamond_username"], "dia1")
        self.assertEqual((rows["Boss"]["sponsor_username"], rows["Boss"]["sponsor_name"]), ("", None))

    def test_the_list_resolves_names_in_one_extra_query(self):
        for n in range(5):
            DistributorInvite.objects.create(site=self.site, username=f"u{n}", mobile=f"+63917000002{n}",
                                             sponsor_username="u0", diamond_username="u1")
        with self.assertNumQueries(6) as ctx:
            self.get(self.url())
        self.assertTrue(ctx)


class ImportTests(AddCase):
    FILE = (NEW_HEADER +
            "alpha,09170000001,Al,Pha,Member,Director,boss,dia\n"
            "beta,09170000002,Be,Ta,,,,\n"
            "ALPHA,09170000003,Dup,,,,,\n"
            "gamma,12345,Bad,Mobile,,,,\n"
            "delta,09170000002,Same,Mobile,,,,\n"
            "eps,09170000005,E,P,,Captain,,\n"
            "zeta,09170000006,Z,T,Boss,,,\n"
            ",09170000007,No,Name,,,,\n")

    def test_mixed_file_reports_counts_and_refused_lines_with_reasons(self):
        response = self.upload(self.FILE)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        body = response.json()
        self.assertEqual(body["counts"], {"new": 2, "updated": 0, "unchanged": 0, "refused": 6})
        self.assertEqual(body["refused"], [
            {"line": 4, "reason": "Duplicate username in this file."},
            {"line": 5, "reason": "Invalid mobile number."},
            {"line": 6, "reason": "Same mobile as an earlier row in this file; fix it in Edit."},
            {"line": 7, "reason": "Unknown rank."},
            {"line": 8, "reason": "Unknown type (use Member, Distributor or Affiliate)."},
            {"line": 9, "reason": "Missing username."},
        ])
        alpha = DistributorInvite.objects.get(site=self.site, username="alpha")
        self.assertEqual((alpha.full_name, alpha.membership_type, alpha.rank, alpha.sponsor_username, alpha.diamond_username),
                         ("Al Pha", "member", "director", "boss", "dia"))
        self.assertEqual(DistributorInvite.objects.get(username="beta").membership_type, "distributor")
        self.assertEqual(self.audits("members_distributors_imported"), 1)
        detail = OperatorAuditEntry.objects.get(action="members_distributors_imported").detail
        self.assertNotIn("alpha", str(detail))

    def test_reupload_is_unchanged_and_a_change_is_updated(self):
        self.upload(self.FILE)
        again = self.upload(self.FILE).json()
        self.assertEqual(again["counts"], {"new": 0, "updated": 0, "unchanged": 2, "refused": 6})
        changed = self.upload(NEW_HEADER + "alpha,09170000001,Al,Pha,Member,Gold ED,boss2,dia\n").json()
        self.assertEqual(changed["counts"], {"new": 0, "updated": 1, "unchanged": 0, "refused": 0})
        alpha = DistributorInvite.objects.get(username="alpha")
        self.assertEqual((alpha.rank, alpha.sponsor_username), ("gold_ed", "boss2"))

    def test_a_claimed_row_is_never_touched(self):
        member = Member.objects.create(site=self.site, full_name="Mia", mobile="+639170000009", email="m@x.test",
                                       membership_type="distributor")
        DistributorInvite.objects.create(site=self.site, username="mia", mobile="+639170000009", full_name="Mia",
                                         claimed_at=timezone.now(), claimed_member=member)
        body = self.upload(NEW_HEADER + "mia,09170000009,Changed,Name,Member,Director,s,d\n").json()
        self.assertEqual(body["counts"]["refused"], 1)
        self.assertEqual(body["refused"][0]["reason"], "Already claimed by the distributor; it cannot be changed.")
        invite = DistributorInvite.objects.get(username="mia")
        self.assertEqual((invite.full_name, invite.rank, invite.sponsor_username, invite.diamond_username, invite.membership_type),
                         ("Mia", None, "", "", "distributor"))
        member.refresh_from_db()
        self.assertEqual((member.full_name, member.membership_type), ("Mia", "distributor"))

    def test_the_old_command_layout_still_works(self):
        body = self.upload("username,mobile,name,email,rank\nold1,09170000031,Old One,old@x.test,Gold ED\nold2,09170000032,,,\n").json()
        self.assertEqual(body["counts"]["new"], 2)
        old = DistributorInvite.objects.get(username="old1")
        self.assertEqual((old.full_name, old.email, old.rank), ("Old One", "old@x.test", "gold_ed"))

    def test_not_text_and_too_big_are_refused(self):
        self.assertIn(self.post(self.import_url(), {}).status_code, (400, 422))
        big = self.upload("username,mobile\\n" + "x" * 1_100_000)
        self.assertEqual(big.status_code, 413)
        self.assertEqual(DistributorInvite.objects.count(), 0)

    def test_another_site_is_untouched(self):
        self.upload(self.FILE)
        self.assertEqual(DistributorInvite.objects.filter(site=self.ben_site).count(), 0)


class EditTests(AddCase):
    """LEGACY-DIST-EDIT (ClickUp z8uq9mqbt2): PATCH .../members/distributors/{invite_id}/ on an unclaimed row."""

    def edit_url(self, invite, site_id=None):
        return f"/v1/sites/{site_id or self.site_id}/members/distributors/{invite.public_id}/"

    def row(self, **kw):
        return DistributorInvite.objects.create(site=self.site, username="Tom01", mobile="+639170000101", full_name="Tom Old",
                                                rank="gold_ed", sponsor_username="boss", diamond_username="dia1",
                                                membership_type="member", **kw)

    def test_edit_changes_name_and_mobile_and_the_list_shows_them(self):
        invite = self.row()
        response = self.patch(self.edit_url(invite), {"first_name": "Tomas", "last_name": "Reyes", "mobile": "0917 000 0202"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        row = response.json()
        self.assertEqual((row["name"], row["mobile_masked"], row["invite_id"]), ("Tomas Reyes", "+63917***0202", invite.public_id))
        self.assertNotIn("+639170000202", response.content.decode())
        listed = self.data()["distributors"][0]
        self.assertEqual((listed["name"], listed["mobile_masked"]), ("Tomas Reyes", "+63917***0202"))
        invite.refresh_from_db()
        self.assertEqual((invite.full_name, invite.mobile), ("Tomas Reyes", "+639170000202"))

    def test_audit_holds_changed_field_names_only(self):
        invite = self.row()
        self.patch(self.edit_url(invite), {"first_name": "Tomas", "last_name": "Reyes", "mobile": "09170000202"})
        entry = OperatorAuditEntry.objects.get(action="members_distributor_edited")
        self.assertEqual(entry.detail, {"invite": invite.public_id, "fields": ["full_name", "mobile"]})
        text = str(entry.detail) + str(entry.target_id)
        for secret in ("0202", "Tomas", "Reyes"):
            self.assertNotIn(secret, text)
        self.patch(self.edit_url(invite), {"first_name": "Tomas", "last_name": "Reyes", "mobile": "09170000303"})
        self.assertEqual(OperatorAuditEntry.objects.filter(action="members_distributor_edited").last().detail["fields"], ["mobile"])

    def test_no_change_answers_200_and_writes_no_audit(self):
        invite = self.row()
        response = self.patch(self.edit_url(invite), {"first_name": "Tom", "last_name": "Old", "mobile": "0917 000 0101"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["name"], "Tom Old")
        self.assertEqual(self.audits("members_distributor_edited"), 0)

    def test_name_only_save_keeps_the_mobile_whether_omitted_or_blank(self):
        invite = self.row()
        for body in ({"first_name": "Tomas", "last_name": "Reyes"}, {"first_name": "Toma", "last_name": "Reyes", "mobile": ""},
                     {"first_name": "Tom", "last_name": "Reyes", "mobile": "  "}):
            response = self.patch(self.edit_url(invite), body)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["mobile_masked"], "+63917***0101")
        invite.refresh_from_db()
        self.assertEqual((invite.full_name, invite.mobile), ("Tom Reyes", "+639170000101"))
        self.assertEqual(self.audits("members_distributor_edited"), 3)

    def test_the_rows_own_mobile_passes_and_another_rows_is_refused(self):
        invite = self.row()
        DistributorInvite.objects.create(site=self.site, username="other", mobile="+639170000555")
        self.assertEqual(self.patch(self.edit_url(invite), {"first_name": "Tim", "mobile": "09170000101"}).status_code, 200)
        body = self.error(self.patch(self.edit_url(invite), {"first_name": "Tim", "mobile": "09170000555"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["mobile"], ["This mobile number is already in your list."])
        invite.refresh_from_db()
        self.assertEqual(invite.mobile, "+639170000101")

    def test_bad_mobile_and_long_name_give_the_add_form_errors(self):
        invite = self.row()
        body = self.error(self.patch(self.edit_url(invite), {"first_name": "A", "mobile": "123"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["mobile"], ["Enter a valid Philippine mobile number."])
        body = self.error(self.patch(self.edit_url(invite), {"first_name": "A" * 130, "mobile": "09170000101"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["first_name"], ["A value is too long."])
        self.assertEqual(self.audits("members_distributor_edited"), 0)

    def claimed(self, username="mia", mobile="+639170000009", handle="miahandle"):
        member = Member.objects.create(site=self.site, full_name="Mia", mobile=mobile, email="m@x.test",
                                       membership_type="distributor", referral_username=handle)
        invite = DistributorInvite.objects.create(site=self.site, username=username, mobile=mobile, full_name="Mia",
                                                  claimed_at=timezone.now(), claimed_member=member)
        return invite, member

    def test_claimed_mobile_is_refused_but_its_own_numbers_pass(self):
        invite, member = self.claimed()
        body = self.error(self.patch(self.edit_url(invite), {"first_name": "X", "mobile": "09179990001"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["mobile"], ["This member changes their mobile number in their own Account."])
        invite.refresh_from_db()
        self.assertEqual((invite.full_name, invite.mobile), ("Mia", "+639170000009"))
        self.assertEqual(self.audits("members_distributor_edited"), 0)
        member.mobile = "+639170000010"
        member.save(update_fields=["mobile"])
        for same in ("09170000009", "09170000010", ""):  # the invite's, the member's (the list shows it), blank
            self.assertEqual(self.patch(self.edit_url(invite), {"first_name": "Mia", "mobile": same}).status_code, 200)
        invite.refresh_from_db()
        self.assertEqual(invite.mobile, "+639170000009")

    def test_claimed_name_rank_sponsor_and_diamond_are_editable_and_rank_refreshes_groups(self):
        invite, member = self.claimed()
        with mock.patch("apps.members.services._auto_groups") as groups:
            response = self.patch(self.edit_url(invite), {"first_name": "Mia", "last_name": "Lopez", "rank": "director",
                                                          "sponsor_username": "boss2", "diamond_username": "dia2"})
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()
        self.assertEqual((row["name"], row["rank"], row["sponsor_username"], row["diamond_username"]),
                         ("Mia Lopez", "director", "boss2", "dia2"))
        groups.assert_called_once_with(member)
        entry = OperatorAuditEntry.objects.get(action="members_distributor_edited")
        self.assertEqual(entry.detail["fields"], ["full_name", "sponsor_username", "diamond_username", "rank"])
        self.assertEqual(self.audits("members_distributor_rank_changed"), 1)

    def test_claimed_username_moves_the_members_handle_the_invite_and_the_downline(self):
        invite, member = self.claimed(username="abundance9", handle="abundance9")
        down = DistributorInvite.objects.create(site=self.site, username="d1", mobile="+639170000301", sponsor_username="Abundance9",
                                                diamond_username="ABUNDANCE9")
        other_site = DistributorInvite.objects.create(site=self.ben_site, username="x1", mobile="+639170000302",
                                                      sponsor_username="abundance9")
        response = self.patch(self.edit_url(invite), {"username": "wellnessbeyond"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["username"], "wellnessbeyond")
        member.refresh_from_db(); invite.refresh_from_db(); down.refresh_from_db(); other_site.refresh_from_db()
        self.assertEqual((member.referral_username, invite.username), ("wellnessbeyond", "wellnessbeyond"))
        self.assertEqual((down.sponsor_username, down.diamond_username), ("wellnessbeyond", "wellnessbeyond"))
        self.assertEqual(other_site.sponsor_username, "abundance9")
        edited = OperatorAuditEntry.objects.get(action="members_distributor_edited")
        self.assertEqual(edited.detail["invites_updated"], 1)
        self.assertEqual(edited.detail["invite_ids"], [down.public_id])
        handle = OperatorAuditEntry.objects.get(action="members_referral_username_changed")
        self.assertEqual(handle.detail["invite_ids"], [down.public_id])
        for entry in (edited, handle):
            self.assertNotIn("wellness", str(entry.detail))
            self.assertNotIn("abundance", str(entry.detail))

    def test_claimed_username_taken_or_bad_is_a_username_field_error(self):
        invite, member = self.claimed(username="abundance9", handle="abundance9")
        DistributorInvite.objects.create(site=self.site, username="Taken1", mobile="+639170000303")
        for name in ("taken1", "TAKEN1"):
            body = self.error(self.patch(self.edit_url(invite), {"username": name}), 400, "invalid_request")
            self.assertEqual(list(body["fields"]), ["username"])
        body = self.error(self.patch(self.edit_url(invite), {"username": "   "}), 400, "invalid_request")
        self.assertEqual(list(body["fields"]), ["username"])
        member.refresh_from_db(); invite.refresh_from_db()
        self.assertEqual((member.referral_username, invite.username), ("abundance9", "abundance9"))
        self.assertEqual(self.audits("members_distributor_edited"), 0)

    def test_unclaimed_username_edit_cascades_case_insensitively_and_other_site_is_untouched(self):
        invite = self.row()
        down = DistributorInvite.objects.create(site=self.site, username="d1", mobile="+639170000301", sponsor_username="TOM01",
                                                diamond_username="tom01")
        unrelated = DistributorInvite.objects.create(site=self.site, username="d2", mobile="+639170000304", sponsor_username="boss")
        foreign = DistributorInvite.objects.create(site=self.ben_site, username="x1", mobile="+639170000302",
                                                   sponsor_username="Tom01")
        response = self.patch(self.edit_url(invite), {"username": "NewName"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["username"], "NewName")
        for r in (invite, down, unrelated, foreign):
            r.refresh_from_db()
        self.assertEqual((invite.username, down.sponsor_username, down.diamond_username), ("NewName", "NewName", "NewName"))
        self.assertEqual((unrelated.sponsor_username, foreign.sponsor_username), ("boss", "Tom01"))
        entry = OperatorAuditEntry.objects.get(action="members_distributor_edited")
        self.assertEqual(entry.detail, {"invite": invite.public_id, "fields": ["username"], "invites_updated": 1,
                                        "invite_ids": [down.public_id]})

    def test_unclaimed_username_is_unique_per_site_ignoring_case_and_its_own_case_change_passes(self):
        invite = self.row()
        DistributorInvite.objects.create(site=self.site, username="Other", mobile="+639170000305")
        DistributorInvite.objects.create(site=self.ben_site, username="Free1", mobile="+639170000306")
        body = self.error(self.patch(self.edit_url(invite), {"username": "OTHER"}), 400, "invalid_request")
        self.assertEqual(body["fields"]["username"], ["This username is already in your list."])
        self.assertEqual(self.patch(self.edit_url(invite), {"username": "tom01"}).status_code, 200)  # own name, new case
        self.assertEqual(self.patch(self.edit_url(invite), {"username": "Free1"}).status_code, 200)  # other site's name is free
        blank = self.error(self.patch(self.edit_url(invite), {"username": ""}), 400, "invalid_request")
        self.assertEqual(blank["fields"]["username"], ["Enter the username."])

    def test_rank_sponsor_diamond_edit_clear_and_omitted_keep(self):
        invite = self.row()
        row = self.patch(self.edit_url(invite), {"rank": "director", "sponsor_username": "s2"}).json()
        self.assertEqual((row["rank"], row["sponsor_username"], row["diamond_username"], row["name"]),
                         ("director", "s2", "dia1", "Tom Old"))
        row = self.patch(self.edit_url(invite), {"rank": "", "diamond_username": ""}).json()
        self.assertEqual((row["rank"], row["sponsor_username"], row["diamond_username"]), (None, "s2", ""))
        body = self.error(self.patch(self.edit_url(invite), {"rank": "emperor"}), 400, "invalid_request")
        self.assertEqual(list(body["fields"]), ["rank"])
        body = self.error(self.patch(self.edit_url(invite), {"sponsor_username": "s" * 81}), 400, "invalid_request")
        self.assertEqual(list(body["fields"]), ["sponsor_username"])
        invite.refresh_from_db()
        self.assertEqual((invite.rank, invite.sponsor_username, invite.membership_type), (None, "s2", "member"))

    def test_type_sets_an_unclaimed_row_and_dash_rows_stay_masked(self):
        invite = self.row()
        response = self.patch(self.edit_url(invite), {"first_name": "T", "type": "distributor"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("mobile", response.json())
        invite.refresh_from_db()
        self.assertEqual(invite.membership_type, "distributor")

    def test_gates_and_isolation(self):
        invite = self.row()
        foreign = DistributorInvite.objects.create(site=self.ben_site, username="b1", mobile="+639170000888", full_name="Ben One")
        body = {"first_name": "Z", "mobile": "09170000999"}
        self.error(self.patch(self.edit_url(invite), body, client=self.ben), 404, "not_found")
        self.error(self.patch(self.edit_url(invite, self.ben_site_id), body), 404, "not_found")
        self.error(self.patch(self.edit_url(foreign), body), 404, "not_found")  # another site's invite id on my site
        self.error(self.patch(f"/v1/sites/{self.site_id}/members/distributors/inv_missing/", body), 404, "not_found")
        with override_settings(MEMBERS_ENABLED=False):
            self.error(self.patch(self.edit_url(invite), body), 404, "not_found")
        with override_settings(LEGACY_DISTRIBUTOR_SITE_PUBLIC_ID="site_someoneelse"):
            self.error(self.patch(self.edit_url(invite), body), 404, "not_found")
        foreign.refresh_from_db(); invite.refresh_from_db()
        self.assertEqual((foreign.full_name, invite.full_name), ("Ben One", "Tom Old"))
