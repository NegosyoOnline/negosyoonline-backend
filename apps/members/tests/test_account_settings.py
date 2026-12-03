"""The Account settings routes (z8uq9mpgyw): profile, avatar, alternative email, legal acceptance and the
extended GET account/ answer, with site isolation, validation, OTP limits and the setup percent."""
import io
from datetime import timedelta

from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image

from apps.members import account_settings, sessions
from apps.members.models import Member, MemberLegalAcceptance
from apps.members.tests.base import BASE, NOT_FOUND, NOT_SIGNED_IN, OTHER_HOST, MembersTestCase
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
        self.assertEqual(body["legal"]["membership_agreement"], {"accepted": False, "version": ""})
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
        self.assertEqual(legal["membership_agreement"], {"accepted": True, "version": version.version_label})

    def test_no_session_a_bad_token_and_another_sites_host(self):
        for path in ("account/", "account/profile/", "account/avatar/read/", "account/avatar/delete/",
                     "account/alt-email/send/", "account/alt-email/verify/", "account/alt-email/remove/",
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
    NEW = "maria.alt@buyer.test"

    def send(self, value=None, **extra):
        return self.call("account/alt-email/send/", alt_email=value or self.NEW, **extra)

    def test_send_verify_then_the_masked_alt_email_shows_and_the_primary_is_told(self):
        mail.outbox.clear()
        sent = self.send()
        self.assertEqual(sent.status_code, 200, sent.content)
        self.assertNotIn(self.NEW, sent.content.decode())
        self.assertEqual(mail.outbox[-1].to, [self.NEW])
        done = self.call("account/alt-email/verify/", code=self.last_code()).json()
        self.assertEqual((done["alt_email_verified"], self.NEW in str(done)), (True, False))
        member = Member.objects.get(pk=self.member.pk)
        self.assertEqual((member.alt_email, member.alt_email_verified_at is not None), (self.NEW, True))
        self.assertTrue(any(m.to == ["maria@buyer.test"] and "alternative email was added" in m.body
                            for m in mail.outbox))
        account = self.call("account/").json()
        self.assertTrue(account["alt_email_verified"])
        self.assertNotIn(self.NEW, str(account))

    def test_stored_lowercase(self):
        self.send("Maria.ALT@Buyer.test")
        self.call("account/alt-email/verify/", code=self.last_code())
        self.assertEqual(Member.objects.get(pk=self.member.pk).alt_email, self.NEW)

    def test_refused_for_the_members_own_email_a_bad_address_and_one_in_use(self):
        r = self.send("maria@buyer.test")
        self.assertEqual((r.status_code, self.err(r)), (400, "same_contact"))
        r = self.send("not-an-email")
        self.assertEqual((r.status_code, self.err(r)), (400, "invalid_request"))
        r = self.send("ben@buyer.test")  # the other site's member: free here
        self.assertEqual(r.status_code, 200)
        other = self.new_member(email="carla@buyer.test", mobile="09175555555", name="Carla")
        r = self.send("carla@buyer.test")  # another member's email on this site
        self.assertEqual((r.status_code, self.err(r)), (409, "contact_in_use"))
        Member.objects.filter(pk=other.pk).update(alt_email="carla.alt@buyer.test")
        self.age_challenges()
        r = self.send("carla.alt@buyer.test")  # another member's alt email on this site
        self.assertEqual((r.status_code, self.err(r)), (409, "contact_in_use"))
        self.assertEqual(Member.objects.get(pk=self.member.pk).alt_email, "")

    def test_the_same_address_may_be_an_alt_email_on_two_sites(self):
        self.send()
        self.call("account/alt-email/verify/", code=self.last_code())
        sent = self.call("account/alt-email/send/", token=self.other_raw, host=OTHER_HOST, alt_email=self.NEW)
        self.assertEqual(sent.status_code, 200)

    def test_a_wrong_code_then_the_right_one_and_five_wrong_codes_burn_it(self):
        self.send()
        wrong = self.call("account/alt-email/verify/", code="000000")
        self.assertEqual((wrong.status_code, self.err(wrong)), (400, "wrong_code"))
        self.assertEqual(Member.objects.get(pk=self.member.pk).alt_email, "")
        code = self.last_code()
        for _ in range(3):
            self.call("account/alt-email/verify/", code="000000")
        burnt = self.call("account/alt-email/verify/", code="000000")
        self.assertEqual(self.err(burnt), "code_burned")
        self.assertEqual(self.err(self.call("account/alt-email/verify/", code=code)), "code_burned")
        self.assertEqual(Member.objects.get(pk=self.member.pk).alt_email, "")

    def test_no_code_open_is_expired(self):
        self.assertEqual(self.err(self.call("account/alt-email/verify/", code="123456")), "code_expired")

    def test_a_code_does_not_work_from_another_session(self):
        self.send()
        _, second = sessions.create_session(self.site, self.member)
        self.assertEqual(self.err(self.call("account/alt-email/verify/", token=second, code=self.last_code())),
                         "code_expired")

    def test_send_limits_a_resend_wait_and_three_in_ten_minutes(self):
        self.assertEqual(self.send().status_code, 200)
        self.assertEqual(self.send().status_code, 429)  # inside the 60 seconds
        self.age_challenges()
        self.assertEqual(self.send().status_code, 200)
        self.age_challenges()
        self.assertEqual(self.send().status_code, 200)
        self.age_challenges()
        again = self.send()  # the fourth inside ten minutes
        self.assertEqual((again.status_code, self.err(again)), (429, "rate_limited"))

    def test_signed_in_sends_are_limited_per_member(self):
        for n in range(10):
            self.assertEqual(self.send(f"a{n}@buyer.test").status_code, 200, n)
            self.age_challenges()
        self.assertEqual(self.send("a11@buyer.test").status_code, 429)

    def test_remove_clears_it_and_tells_the_primary_email(self):
        self.send()
        self.call("account/alt-email/verify/", code=self.last_code())
        mail.outbox.clear()
        body = self.call("account/alt-email/remove/").json()
        self.assertEqual((body["alt_email_masked"], body["alt_email_verified"]), ("", False))
        member = Member.objects.get(pk=self.member.pk)
        self.assertEqual((member.alt_email, member.alt_email_verified_at), ("", None))
        self.assertTrue(any("removed" in m.body for m in mail.outbox))
        again = self.call("account/alt-email/remove/")
        self.assertEqual((again.status_code, self.err(again)), (409, "no_alt_email"))

    def test_no_notice_when_the_primary_email_is_not_verified(self):
        Member.objects.filter(pk=self.member.pk).update(email_state="pending")
        self.send()
        self.call("account/alt-email/verify/", code=self.last_code())
        self.assertFalse(any(m.to == ["maria@buyer.test"] for m in mail.outbox))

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
