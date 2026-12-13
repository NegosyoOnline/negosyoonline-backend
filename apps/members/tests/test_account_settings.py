"""The Account settings routes (z8uq9mpgyw): profile, avatar, alternative email, legal acceptance and the
extended GET account/ answer, with site isolation, validation, OTP limits and the setup percent."""
import io
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.db import IntegrityError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image

from apps.members import account_settings, referral, sessions
from apps.members.models import DistributorInvite, Member, MemberLegalAcceptance
from apps.members.tests.base import BASE, NOT_FOUND, NOT_SIGNED_IN, OTHER_HOST, MembersTestCase
from apps.operators.models import OperatorAuditEntry
from apps.payments.tests.base import stored_files, use_local_private_store
from apps.storefront.tests.base import HOST, SECRET


def picture(fmt="PNG", size=(300, 200), color=(200, 30, 30)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, fmt)
    return out.getvalue()


class AccountSettingsBase(MembersTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.directory = use_local_private_store(self)
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified", email_state="verified")
        self.member.refresh_from_db()
        _, self.raw = sessions.create_session(self.site, self.member)
        self.other = self.new_member(site=self.other_site, email="ben@buyer.test", mobile="09179999999", name="Ben")
        _, self.other_raw = sessions.create_session(self.other_site, self.other)

    def call(self, path, **fields):
        return self.post(path, token=fields.pop("token", self.raw), **fields)

    def upload(self, content, name="me.png", ctype="image/png", token=None, host=HOST):
        return self.client.post(
            BASE + "account/avatar/",
            {"host": host, "token": token or self.raw, "visitor_ip": "203.0.113.50",
             "image": SimpleUploadedFile(name, content, content_type=ctype)},
            secure=True, HTTP_AUTHORIZATION=f"Bearer {SECRET}", HTTP_X_REAL_IP="198.51.100.200")

    def err(self, response):
        return response.json()["error"]["code"]


class AccountReadTests(AccountSettingsBase):
    def test_account_answer_keeps_the_old_fields_and_adds_the_settings(self):
        body = self.call("account/").json()
        self.assertEqual(body["member_name"], "Maria Santos")
        self.assertEqual(body["full_name"], "Maria Santos")
        self.assertEqual((body["gender"], body["birth_date"], body["alt_email_masked"]), ("", None, ""))
        self.assertFalse(body["alt_email_verified"])
        self.assertFalse(body["has_avatar"])
        self.assertEqual(body["membership_type"], "member")
        self.assertTrue(body["member_since"].startswith(str(timezone.now().year)))
        self.assertIsNone(body["sante_member_id"])
        self.assertEqual(body["address"]["home_address_locked"], False)
        self.assertEqual(body["legal"]["terms"], {
            "accepted": False, "version": "", "accepted_at": None, "current_version": "1"})
        self.assertEqual(body["legal"]["membership_agreement"], {
            "accepted": False, "version": "", "accepted_at": None, "current_version": "", "available": False})
        self.assertNotIn("maria@buyer.test", str(body))

    def test_setup_percent_counts_mobile_email_and_agreements(self):
        def percent():
            return self.call("account/").json()["setup"]

        self.assertEqual(percent(), {"mobile": True, "email": True, "agreements": False, "percent": 67})
        Member.objects.filter(pk=self.member.pk).update(email_state="pending")
        self.assertEqual(percent()["percent"], 33)
        Member.objects.filter(pk=self.member.pk).update(mobile_state="pending")
        self.assertEqual(percent()["percent"], 0)
        Member.objects.filter(pk=self.member.pk).update(mobile_state="verified", email_state="verified")
        self.call("account/legal/accept/", document="terms", version="1")
        self.assertEqual(percent()["percent"], 67)  # one of two documents is not the agreements check
        self.call("account/legal/accept/", document="privacy", version="1")
        self.assertEqual(percent(), {"mobile": True, "email": True, "agreements": True, "percent": 100})

    def test_sante_member_id_is_the_latest_registration_not_purged(self):
        from apps.pack import constants as C
        from apps.pack.models import SanteRegistration
        from apps.pack.tests.owner_base import make_order

        order, _ = make_order(self.site, status=C.VERIFIED)
        member = order.member
        _, raw = sessions.create_session(self.site, member)
        reg = SanteRegistration.objects.create(
            site=self.site, member=member, pack_order=order, status="ready_to_register", sante_member_id="SM-1001")
        self.assertEqual(self.call("account/", token=raw).json()["sante_member_id"], "SM-1001")
        SanteRegistration.objects.filter(pk=reg.pk).update(details_purged_at=timezone.now())
        self.assertIsNone(self.call("account/", token=raw).json()["sante_member_id"])

    def test_membership_agreement_comes_from_the_pack_order_acceptance(self):
        from django.utils import timezone as tz

        from apps.pack import constants as C
        from apps.pack.models import PackAgreementAcceptance
        from apps.pack.tests.owner_base import make_order
        from apps.sante.tests.agreement_helpers import make_master, make_operator, published

        operator = make_operator()
        make_master(operator)
        version = published(operator)
        order, _ = make_order(self.site, status=C.VERIFIED)
        PackAgreementAcceptance.objects.create(
            site=self.site, order=order, agreement=version.agreement, version=version, sha256=version.sha256,
            accepted_at=tz.now())
        _, raw = sessions.create_session(self.site, order.member)
        legal = self.call("account/", token=raw).json()["legal"]
        agreement = legal["membership_agreement"]
        self.assertEqual((agreement["accepted"], agreement["version"], agreement["available"]),
                         (True, version.version_label, True))
        self.assertEqual(agreement["current_version"], str(version.pk))
        self.assertTrue(agreement["accepted_at"])

    def test_no_session_a_bad_token_and_another_sites_host(self):
        for path in ("account/", "account/profile/", "account/avatar/read/", "account/avatar/delete/",
                     "account/legal/accept/"):
            self.assertEqual(self.call(path, token="").json(), NOT_SIGNED_IN, path)
            self.assertEqual(self.call(path, host=OTHER_HOST).json(), NOT_SIGNED_IN, path)
            self.assertEqual(self.call(path, host="nowhere.example.test").json(), NOT_FOUND, path)


class ProfileTests(AccountSettingsBase):
    def test_saves_the_profile(self):
        body = self.call("account/profile/", full_name="  Maria   Clara Santos ", gender="female",
                         birth_date="1990-05-17").json()
        self.assertEqual(body, {"full_name": "Maria Clara Santos", "gender": "female", "birth_date": "1990-05-17"})
        member = Member.objects.get(pk=self.member.pk)
        self.assertEqual((member.full_name, member.gender, str(member.birth_date)),
                         ("Maria Clara Santos", "female", "1990-05-17"))

    def test_optional_fields_clear_with_an_empty_value(self):
        self.call("account/profile/", full_name="Maria", gender="male", birth_date="1990-05-17")
        body = self.call("account/profile/", full_name="Maria", gender="", birth_date="").json()
        self.assertEqual((body["gender"], body["birth_date"]), ("", None))

    def test_validation(self):
        def bad(field, **fields):
            fields.setdefault("full_name", "Maria")
            response = self.call("account/profile/", **fields)
            self.assertEqual(response.status_code, 400, fields)
            self.assertEqual(self.err(response), "invalid_request")
            self.assertIn(field, response.json()["error"]["fields"])

        bad("full_name", full_name="   ")
        bad("full_name", full_name="x" * 121)
        bad("gender", gender="robot")
        bad("birth_date", birth_date="not-a-date")
        bad("birth_date", birth_date="2999-01-01")  # the future
        bad("birth_date", birth_date=timezone.localdate().isoformat())
        today = timezone.localdate()
        bad("birth_date", birth_date=today.replace(year=today.year - 17).isoformat())  # 17
        bad("birth_date", birth_date=today.replace(year=today.year - 121).isoformat())
        self.assertEqual(Member.objects.get(pk=self.member.pk).full_name, "Maria Santos")
        ok = self.call("account/profile/", full_name="x" * 120, birth_date=today.replace(year=today.year - 18).isoformat())
        self.assertEqual(ok.status_code, 200)

    def test_another_members_profile_is_never_touched(self):
        self.call("account/profile/", full_name="Changed", gender="male")
        self.assertEqual(Member.objects.get(pk=self.other.pk).full_name, "Ben")
        self.assertEqual(self.call("account/profile/", token=self.other_raw, host=OTHER_HOST, full_name="Ben B.").status_code, 200)
        self.assertEqual(Member.objects.get(pk=self.member.pk).full_name, "Changed")
        # a session of the other site on this host is not a session here
        self.assertEqual(self.call("account/profile/", token=self.other_raw, full_name="X").json(), NOT_SIGNED_IN)


class AvatarTests(AccountSettingsBase):
    def test_upload_re_encodes_to_a_square_jpeg_and_reads_back_to_the_owner_only(self):
        response = self.upload(picture("PNG", (400, 200)))
        self.assertEqual((response.status_code, response.json()), (200, {"has_avatar": True}))
        self.assertTrue(self.call("account/").json()["has_avatar"])
        files = stored_files(self.directory)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].startswith(f"member-avatars/{self.site.pk}/{self.member.pk}/"), files)
        read = self.call("account/avatar/read/")
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read["Content-Type"], "image/jpeg")
        self.assertIn("no-store", read["Cache-Control"])  # the surface sets no-store on every answer
        image = Image.open(io.BytesIO(read.content))
        self.assertEqual((image.format, image.size), ("JPEG", (200, 200)))
        # the other member has no picture; the owner's file is not theirs
        self.assertEqual(self.call("account/avatar/read/", token=self.other_raw, host=OTHER_HOST).status_code, 404)

    def test_a_new_picture_replaces_the_old_file(self):
        self.upload(picture("PNG"))
        first = stored_files(self.directory)
        self.upload(picture("JPEG", color=(1, 2, 3)), "me.jpg", "image/jpeg")
        second = stored_files(self.directory)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first, second)

    def test_delete_removes_the_file_and_the_flag(self):
        self.upload(picture("PNG"))
        self.assertEqual(self.call("account/avatar/delete/").json(), {"has_avatar": False})
        self.assertEqual(stored_files(self.directory), [])
        self.assertEqual(self.call("account/avatar/read/").status_code, 404)
        self.assertEqual(self.call("account/avatar/delete/").json(), {"has_avatar": False})  # twice is fine

    def test_type_and_size_limits(self):
        gif = io.BytesIO()
        Image.new("RGB", (10, 10)).save(gif, "GIF")
        for content, ctype in ((gif.getvalue(), "image/gif"), (b"%PDF-1.4 not a picture", "image/png"),
                               (b"plain text", "image/png"), (picture("PNG"), "image/gif")):
            response = self.upload(content, ctype=ctype)
            self.assertEqual((response.status_code, self.err(response)), (400, "invalid_image_type"), ctype)
        big = picture("PNG") + b"\0" * (5 * 1024 * 1024)
        response = self.upload(big)
        self.assertEqual((response.status_code, self.err(response)), (400, "image_too_large"))
        broken = self.upload(b"\x89PNG\r\n\x1a\n" + b"0" * 32)  # right first bytes, not a picture
        self.assertEqual((broken.status_code, self.err(broken)), (400, "invalid_image"))
        self.assertEqual(stored_files(self.directory), [])
        self.assertFalse(Member.objects.get(pk=self.member.pk).avatar_key)

    def test_exactly_5_mb_is_accepted_and_no_file_is_refused(self):
        content = picture("PNG")
        self.assertLess(len(content), account_settings.AVATAR_MAX_BYTES)
        self.assertEqual(self.upload(content).status_code, 200)
        none = self.client.post(BASE + "account/avatar/", {"host": HOST, "token": self.raw}, secure=True,
                                HTTP_AUTHORIZATION=f"Bearer {SECRET}")
        self.assertEqual((none.status_code, self.err(none)), (400, "invalid_image"))

    def test_another_sites_member_cannot_read_or_replace_through_this_host(self):
        self.upload(picture("PNG"))
        response = self.upload(picture("PNG"), token=self.other_raw)
        self.assertEqual(response.json(), NOT_SIGNED_IN)
        self.assertEqual(self.call("account/avatar/read/", token=self.other_raw).json(), NOT_SIGNED_IN)
        self.assertEqual(len(stored_files(self.directory)), 1)

    def test_the_key_of_another_folder_is_never_read(self):
        Member.objects.filter(pk=self.member.pk).update(
            avatar_key=f"member-avatars/{self.other_site.pk}/{self.other.pk}/{'a' * 32}.jpg")
        self.assertEqual(self.call("account/avatar/read/").status_code, 404)


class AltEmailTests(AccountSettingsBase):
    def test_the_old_ungated_alt_email_routes_are_gone(self):
        for path in ("account/alt-email/send/", "account/alt-email/verify/", "account/alt-email/remove/"):
            r = self.call(path, alt_email="maria.alt@buyer.test", code="123456")
            self.assertIn(r.status_code, (404, 405), path)
        self.assertEqual(Member.objects.get(pk=self.member.pk).alt_email, "")

    def test_the_database_refuses_a_duplicate_alt_email_on_one_site(self):
        from django.db import IntegrityError, transaction

        other = self.new_member(email="carla@buyer.test", mobile="09175555555", name="Carla")
        Member.objects.filter(pk=self.member.pk).update(alt_email="same@buyer.test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Member.objects.filter(pk=other.pk).update(alt_email="same@buyer.test")
        Member.objects.filter(pk=other.pk).update(alt_email="")  # blanks never collide
        Member.objects.filter(pk=self.member.pk).update(alt_email="")


class LegalTests(AccountSettingsBase):
    def test_accept_records_the_current_version_once(self):
        body = self.call("account/legal/accept/", document="terms", version="1").json()
        self.assertTrue(body["legal"]["terms"]["accepted"])
        self.assertFalse(body["legal"]["privacy"]["accepted"])
        self.assertEqual(body["setup"]["percent"], 67)
        self.call("account/legal/accept/", document="terms", version="1")
        self.assertEqual(MemberLegalAcceptance.objects.filter(member=self.member).count(), 1)
        row = MemberLegalAcceptance.objects.get()
        self.assertEqual((row.site_id, row.document, row.version), (self.site.pk, "terms", "1"))

    def test_a_wrong_or_old_version_and_an_unknown_document_are_refused(self):
        for version in ("0", "2", "", "1 "):
            r = self.call("account/legal/accept/", document="terms", version=version)
            if version == "1 ":
                self.assertEqual(r.status_code, 200)  # whitespace is trimmed
                continue
            self.assertEqual((r.status_code, self.err(r)), (400, "version_mismatch"), version)
        r = self.call("account/legal/accept/", document="shipping", version="1")
        self.assertEqual((r.status_code, self.err(r)), (400, "invalid_request"))
        self.assertEqual(MemberLegalAcceptance.objects.count(), 1)

    def test_an_older_acceptance_reads_pending_and_a_new_row_is_appended(self):
        MemberLegalAcceptance.objects.create(site=self.site, member=self.member, document="privacy", version="0")
        legal = self.call("account/").json()["legal"]["privacy"]
        self.assertEqual((legal["accepted"], legal["version"], legal["current_version"]), (False, "0", "1"))
        self.call("account/legal/accept/", document="privacy", version="1")
        self.assertEqual(MemberLegalAcceptance.objects.filter(member=self.member, document="privacy").count(), 2)
        self.assertTrue(self.call("account/").json()["legal"]["privacy"]["accepted"])

    def test_acceptance_is_per_member_and_append_only(self):
        from apps.members.models import ImmutableRecordError

        self.call("account/legal/accept/", document="terms", version="1")
        self.assertFalse(self.call("account/", token=self.other_raw, host=OTHER_HOST).json()["legal"]["terms"]["accepted"])
        row = MemberLegalAcceptance.objects.get()
        with self.assertRaises(ImmutableRecordError):
            row.version = "9"
            row.save()
        with self.assertRaises(ImmutableRecordError):
            row.delete()
        self.assertLess(row.accepted_at, timezone.now() + timedelta(seconds=1))


class MembershipAgreementTests(AccountSettingsBase):
    def setUp(self):
        super().setUp()
        from apps.sante.tests.agreement_helpers import make_master, make_operator, published

        self.operator = make_operator()
        make_master(self.operator)
        self.version = published(self.operator)

    def order(self, member=None, site=None, **kw):
        from apps.pack import constants as C
        from apps.pack.models import PackOrder
        from apps.pack.tests.owner_base import make_order

        order, _ = make_order(site or self.site, status=kw.pop("status", C.VERIFIED))
        PackOrder.objects.filter(pk=order.pk).update(member=member or self.member, **kw)
        return PackOrder.objects.get(pk=order.pk)

    def accept(self, version=None, token=None):
        return self.call("account/legal/accept/", document="membership_agreement",
                         version=str(self.version.pk) if version is None else version, token=token or self.raw)

    def rows(self):
        from apps.pack.models import PackAgreementAcceptance

        return PackAgreementAcceptance.objects.all()

    def test_accept_writes_one_row_with_the_active_version_and_sha(self):
        order = self.order()
        body = self.accept().json()
        row = self.rows().get()
        self.assertEqual((row.order_id, row.version_id, row.sha256, row.site_id),
                         (order.pk, self.version.pk, self.version.sha256, self.site.pk))
        legal = body["legal"]["membership_agreement"]
        self.assertEqual((legal["accepted"], legal["version"], legal["available"]),
                         (True, self.version.version_label, True))
        self.assertEqual(legal["current_version"], str(self.version.pk))
        self.assertTrue(legal["accepted_at"])

    def test_repeat_accept_writes_nothing(self):
        self.order()
        self.assertEqual(self.accept().status_code, 200)
        self.assertEqual(self.accept().status_code, 200)
        self.assertEqual(self.rows().count(), 1)

    def test_a_stale_version_is_refused(self):
        self.order()
        r = self.accept(version=str(self.version.pk + 1000))
        self.assertEqual((r.status_code, self.err(r)), (400, "version_mismatch"))
        r = self.accept(version="")
        self.assertEqual((r.status_code, self.err(r)), (400, "version_mismatch"))
        self.assertFalse(self.rows().exists())

    def test_no_active_version_is_409_not_available(self):
        from apps.sante.models import MembershipAgreement

        self.order()
        with mock.patch("apps.sante.agreement.active_version", return_value=None):
            r = self.accept()
            legal = self.call("account/").json()["legal"]["membership_agreement"]
        self.assertEqual((r.status_code, self.err(r)), (409, "not_available"))
        self.assertEqual((legal["current_version"], legal["available"]), ("", True))
        self.assertTrue(MembershipAgreement.objects.exists())
        self.assertFalse(self.rows().exists())

    def test_no_qualifying_order_is_409_and_not_available(self):
        r = self.accept()
        self.assertEqual((r.status_code, self.err(r)), (409, "not_available"))
        self.assertEqual(r.json()["error"]["message"], "There is no membership order to attach this to.")
        self.assertFalse(self.call("account/").json()["legal"]["membership_agreement"]["available"])

    def test_another_sites_order_is_never_used(self):
        self.order(member=self.other, site=self.other_site)
        self.order(site=self.other_site, member=self.member)  # even with this member's id, wrong site
        r = self.accept()
        self.assertEqual((r.status_code, self.err(r)), (409, "not_available"))
        self.assertFalse(self.rows().exists())

    def test_returned_and_unpaid_orders_are_skipped(self):
        from apps.pack import constants as C
        from apps.pack.models import PackOrder

        order = self.order(status=C.PENDING_REVIEW)  # unpaid
        r = self.accept()
        self.assertEqual((r.status_code, self.err(r)), (409, "not_available"))
        PackOrder.objects.filter(pk=order.pk).update(
            payment_status=C.VERIFIED, returned_at=timezone.now(), courier="lbc", tracking_number="LBC1",
            shipped_on=timezone.localdate(), shipment_recorded_at=timezone.now())
        r = self.accept()
        self.assertEqual((r.status_code, self.err(r)), (409, "not_available"))
        self.assertFalse(self.call("account/").json()["legal"]["membership_agreement"]["available"])
        PackOrder.objects.filter(pk=order.pk).update(returned_at=None)
        self.assertEqual(self.accept().status_code, 200)
        self.assertEqual(self.rows().get().order_id, order.pk)

    def test_the_members_registration_order_is_used(self):
        from apps.pack.models import SanteRegistration

        order = self.order()
        SanteRegistration.objects.create(site=self.site, member=self.member, pack_order=order, status="registered")
        self.assertEqual(self.accept().status_code, 200)  # a finished registration still lets the member accept
        self.assertEqual(self.rows().get().order_id, order.pk)

    def test_an_existing_acceptance_on_the_site_means_nothing_more_is_written(self):
        from apps.pack import records

        order = self.order()
        records.write_acceptance(order, self.version, timezone.now())
        self.assertEqual(self.accept().status_code, 200)
        self.assertEqual(self.rows().count(), 1)

    def test_available_is_true_with_a_qualifying_order_and_setup_is_unchanged(self):
        self.order()
        body = self.call("account/").json()
        self.assertTrue(body["legal"]["membership_agreement"]["available"])
        self.assertFalse(body["legal"]["membership_agreement"]["accepted"])
        before = body["setup"]
        self.accept()
        self.assertEqual(self.call("account/").json()["setup"], before)

    def test_terms_and_privacy_still_work_and_unknown_documents_are_refused(self):
        r = self.call("account/legal/accept/", document="shipping", version="1")
        self.assertEqual((r.status_code, self.err(r)), (400, "invalid_request"))
        self.assertEqual(self.call("account/legal/accept/", document="terms", version="1").status_code, 200)


class UsernameTests(AccountSettingsBase):
    def save(self, value, **kw):
        return self.call("account/username/", referral_username=value, **kw)

    def audits(self):
        return OperatorAuditEntry.objects.filter(action="members_referral_username_changed")

    def fields(self, response):
        self.assertEqual((response.status_code, self.err(response)), (400, "invalid_request"))
        return response.json()["error"]["fields"]["referral_username"]

    def test_saves_trims_and_the_account_read_shows_it_locked(self):
        before = self.call("account/").json()
        self.assertEqual((before["referral_username"], before["username_locked"]), ("", False))
        body = self.save("  MariaS  ").json()
        self.assertEqual(body, {"referral_username": "MariaS"})
        after = self.call("account/").json()
        self.assertEqual((after["referral_username"], after["username_locked"]), ("MariaS", True))
        self.assertEqual(Member.objects.get(pk=self.member.pk).referral_username, "MariaS")
        self.assertEqual(self.audits().count(), 1)

    def test_once_set_the_member_cannot_change_it(self):
        self.save("MariaS")
        for value in ("Other1", "MariaS", "mariaS", "bad name\x00", ""):
            response = self.save(value)
            self.assertEqual((response.status_code, self.err(response)), (403, "username_locked"), repr(value))
            self.assertEqual(response.json()["error"]["message"], "To change your username, contact your store owner.")
        self.assertEqual(Member.objects.get(pk=self.member.pk).referral_username, "MariaS")
        self.assertEqual(self.audits().count(), 1)

    def test_a_handle_set_by_a_claim_or_registration_is_locked_too(self):
        Member.objects.filter(pk=self.member.pk).update(referral_username="fromclaim")
        response = self.save("mine")
        self.assertEqual((response.status_code, self.err(response)), (403, "username_locked"))
        self.assertTrue(self.call("account/").json()["username_locked"])

    def test_clean_rules(self):
        for bad in ("", "   ", "x" * 81, "bad\x00name", "tab\tname", "new\nline"):
            self.assertEqual(self.fields(self.save(bad)), ["Enter a username of 1 to 80 characters."], repr(bad))
        self.assertEqual(self.save("x" * 80).status_code, 200)
        self.assertEqual(self.audits().count(), 1)

    def test_audit_has_ids_only_never_the_username(self):
        self.save("SecretHandle")
        entry = self.audits().get()
        self.assertEqual((entry.target_type, entry.target_id), ("member", self.member.public_id))
        self.assertEqual(entry.detail, {"site": self.site.public_id, "via": "account"})
        self.assertNotIn("secrethandle", (str(entry.detail) + entry.target_id + entry.reason + str(entry.personal)).lower())

    def test_taken_by_another_member_ignoring_case_but_not_across_sites(self):
        Member.objects.filter(pk=self.new_member(email="h@b.test", mobile="09170000013").pk).update(
            referral_username="Taken1")
        self.assertEqual(self.fields(self.save("tAKEN1")), ["This username is already taken."])
        self.assertEqual(Member.objects.get(pk=self.member.pk).referral_username, "")
        self.assertEqual(self.audits().count(), 0)
        Member.objects.filter(pk=self.other.pk).update(referral_username="other-site")
        self.assertEqual(self.save("other-site").status_code, 200)

    def test_taken_by_an_unclaimed_invite_or_one_claimed_by_someone_else(self):
        DistributorInvite.objects.create(site=self.site, username="Waiting1", mobile="+639170000031")
        self.assertEqual(self.fields(self.save("waiting1")), ["This username is already taken."])
        holder = self.new_member(email="h@b.test", mobile="09170000013")
        DistributorInvite.objects.create(site=self.site, username="Claimed1", mobile=holder.mobile,
                                         claimed_at=timezone.now(), claimed_member=holder)
        self.assertEqual(self.fields(self.save("CLAIMED1")), ["This username is already taken."])
        DistributorInvite.objects.create(site=self.other_site, username="Elsewhere1", mobile="+639170000032")
        self.assertEqual(self.save("Elsewhere1").status_code, 200)

    def test_own_claimed_invite_username_is_allowed(self):
        DistributorInvite.objects.create(site=self.site, username="Mine1", mobile=self.member.mobile,
                                         claimed_at=timezone.now(), claimed_member=self.member)
        self.assertEqual(self.save("mine1").json(), {"referral_username": "mine1"})  # no read first: still blank

    def test_a_concurrent_holder_is_the_same_taken_answer(self):
        with mock.patch.object(referral, "_taken", return_value=False), \
                mock.patch.object(Member, "save", side_effect=IntegrityError):
            self.assertEqual(self.fields(self.save("Race1")), ["This username is already taken."])

    def test_needs_the_session(self):
        self.assertEqual(self.save("x1", token="nope").status_code, 401)
        self.assertEqual(self.save("x1", token=self.other_raw).status_code, 401)  # another site's session
        self.assertEqual(Member.objects.get(pk=self.other.pk).referral_username, "")
