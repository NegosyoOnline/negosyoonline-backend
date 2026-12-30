"""A picture in a Messenger reply (z8uq9n1h19; plan sections 2, 3 and 10.6). Meta is faked at
`messenger._transport`; every name, id and picture is made up."""
import io
import logging
from datetime import timedelta
from email.parser import BytesParser
from email.policy import default
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from PIL import Image, ImageFile
from PIL.PngImagePlugin import PngInfo

from apps.accounts.models import AccountAuditEvent
from apps.accounts.tests.base import ORIGIN
from apps.accounts.tests.test_reviewer_signin import ReviewerCase
from apps.common import private_files
from apps.common.errors import ApiError
from apps.inquiries import messenger, messenger_inbox, pictures, stored
from apps.inquiries.models import (
    InquiryBroadcast, InquiryBroadcastRecipient, InquiryConnection, InquiryConversation, InquiryMessage,
    InquiryMessageImage, InquiryReply,
)
from apps.inquiries.tests.base import KEY
from apps.inquiries.tests.picture_base import PICTURE_ON, PictureCase, picture, upload, use_memory_store
from apps.inquiries.tests.test_messenger import PAGE_A, PAGE_B, PAGE_TOKEN, event
from apps.members.models import Member

SERVER_ERROR = (500, {"error": {"code": 1}})


class Crash(BaseException):
    """A worker that dies: nothing catches it."""


class CleanTests(SimpleTestCase):
    def refused(self, file, message):
        with self.assertRaises(ApiError) as caught:
            pictures.clean(file)
        error = caught.exception
        self.assertEqual((error.status, error.code, error.message), (422, "invalid", message))
        self.assertIn("image", error.fields)

    def test_no_file(self):
        self.refused(None, "Choose a picture.")

    def test_a_disguised_file_is_refused(self):
        self.refused(upload(b"<html><script>alert(1)</script>"), "Choose a JPEG, PNG or WebP picture.")

    def test_a_wrong_type_is_refused(self):
        self.refused(upload(picture("GIF"), content_type="image/gif"), "Choose a JPEG, PNG or WebP picture.")
        self.refused(upload(b"%PDF-1.4 x", content_type="application/pdf"), "Choose a JPEG, PNG or WebP picture.")

    def test_an_oversize_file_is_refused(self):
        self.refused(upload(picture() + b"0" * (4 * 1024 * 1024)), "The picture is at most 4 MB.")

    def test_too_many_pixels_is_refused_before_the_full_decode(self):
        big = picture("PNG", size=(7000, 6000), mode="1", color=0)
        with mock.patch.object(ImageFile.ImageFile, "load", side_effect=AssertionError("decoded")):
            self.refused(upload(big), "That picture has too many pixels. Use a smaller one.")

    def test_a_broken_file_is_refused(self):
        whole = picture("JPEG", size=(400, 300))
        self.refused(upload(whole[: len(whole) // 2], content_type="image/jpeg"), "We could not read that picture.")
        self.refused(upload(b"\x89PNG\r\n\x1a\nnot really"), "We could not read that picture.")

    def test_gps_data_is_gone_and_the_orientation_is_kept(self):
        exif = Image.Exif()
        exif[0x0112] = 6  # turn 90 degrees
        exif[0x8825] = {1: "N", 2: (14.0, 35.0, 0.0)}  # GPS
        buffer = io.BytesIO()
        source = Image.new("RGB", (40, 20), (0, 0, 255))
        source.paste((255, 0, 0), (0, 0, 20, 20))  # the left half is red: on top once turned
        source.save(buffer, "JPEG", exif=exif, comment=b"secret-comment")
        cleaned = pictures.clean(upload(buffer.getvalue(), content_type="image/jpeg"))
        result = Image.open(io.BytesIO(cleaned.content))
        self.assertEqual((cleaned.content_type, cleaned.width, cleaned.height, result.size),
                         ("image/jpeg", 20, 40, (20, 40)))
        self.assertEqual(dict(result.getexif()), {})
        self.assertNotIn(b"secret-comment", cleaned.content)
        self.assertNotIn(b"Exif", cleaned.content)
        top, bottom = result.getpixel((10, 5)), result.getpixel((10, 35))
        self.assertTrue(top[0] > 200 > top[2], top)
        self.assertTrue(bottom[2] > 200 > bottom[0], bottom)

    def test_the_long_side_is_at_most_2048_and_a_png_keeps_its_transparency_but_no_text(self):
        info = PngInfo()
        info.add_text("Location", "secret-location")
        cleaned = pictures.clean(upload(picture("PNG", size=(3000, 1500), mode="RGBA", color=(0, 0, 0, 0),
                                                pnginfo=info)))
        self.assertEqual((cleaned.content_type, cleaned.width, cleaned.height), ("image/png", 2048, 1024))
        self.assertNotIn(b"secret-location", cleaned.content)
        self.assertEqual(Image.open(io.BytesIO(cleaned.content)).getpixel((5, 5))[3], 0)

    def test_a_webp_without_transparency_becomes_a_jpeg(self):
        cleaned = pictures.clean(upload(picture("WEBP"), content_type="image/webp"))
        self.assertEqual(cleaned.content_type, "image/jpeg")

    def test_a_png_that_stays_too_big_becomes_a_jpeg(self):
        buffer = io.BytesIO()
        Image.effect_noise((200, 200), 100).convert("RGB").save(buffer, "JPEG", quality=10)
        source = buffer.getvalue()
        buffer = io.BytesIO()
        Image.open(io.BytesIO(source)).save(buffer, "PNG")
        png = buffer.getvalue()
        with mock.patch.object(pictures, "MAX_BYTES", len(png) // 2), \
                mock.patch.object(pictures.private_files, "check", return_value=(png, "image/png")):
            cleaned = pictures.clean(upload(b"x"))
        self.assertEqual(cleaned.content_type, "image/jpeg")


class ReplyTests(PictureCase):
    def message(self):
        return InquiryMessage.objects.get(conversation=self.conversation, direction="out")

    def thread(self):
        return self.client.get(self.url(), secure=True).json()

    def nothing_saved(self):
        self.assertEqual((InquiryMessageImage.objects.count(), self.files.files, self.meta.sends), (0, {}, []))
        self.assertFalse(InquiryMessage.objects.filter(direction="out").exists())

    def echo(self, image_id=None, *, mid="m_pic_1", psid="psid-1"):
        image_id = image_id or InquiryMessageImage.objects.get().public_id
        payload = event(psid=psid, mid=mid, text=None, echo=True, attachments=["image"])
        payload["entry"][0]["messaging"][0]["message"]["metadata"] = f"im:{image_id}"
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.hook(payload).status_code, 200)

    def test_a_picture_is_sent_once_and_shown_in_the_thread(self):
        response = self.send_picture()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(sorted(response.json()), ["created_at", "error_code", "message_id", "state"])
        self.assertEqual((response.json()["state"], response.json()["error_code"]), ("sent", ""))
        image = InquiryMessageImage.objects.get()
        [send] = self.meta.sends
        self.assertEqual(send["timeout"], 30)
        self.assertEqual(send["message"], {"attachment": {"type": "image", "payload": {"is_reusable": False}},
                                           "metadata": f"im:{image.public_id}"})
        self.assertEqual(send["form"]["messaging_type"], "RESPONSE")
        name, content, content_type = send["files"]["filedata"]
        self.assertEqual((name, content_type), ("picture.jpg" if content_type == "image/jpeg" else "picture.png",
                                                "image/png"))
        self.assertEqual(content, self.files.files[image.storage_key])
        self.assertRegex(image.storage_key, rf"^inquiries/messenger-images/site-{self.site.pk}/[0-9a-f]{{32}}\.png$")
        message = self.message()
        self.assertEqual((message.body, message.attachment_types, message.external_id, message.delivery_state,
                          image.message_id), ("", "image", "m_pic_1", "sent", message.pk))
        self.conversation.refresh_from_db()
        self.assertIs(self.conversation.unread, False)
        data = self.thread()
        shown = data["messages"][-1]
        self.assertEqual((shown["image_id"], shown["attachments"], shown["text"]), (image.public_id, ["image"], ""))
        self.assertNotIn("image_id", data["messages"][0])
        self.assertIs(data["messenger_image_available"], True)
        listed = self.client.get(f"/v1/sites/{self.site_id}/inquiries/conversations/", secure=True).json()
        self.assertIs(listed["items"][0]["answered"], True)

    def test_no_key_link_token_or_upload_id_in_an_answer_log_audit_or_outgoing_call(self):
        root, records = logging.getLogger(), []
        handler = logging.Handler(level=logging.DEBUG)
        handler.emit = lambda record: records.append(record.getMessage())
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        self.meta.script = [SERVER_ERROR]
        answers = [self.send_picture(), self.send_picture(key="pic-key-0002")]
        image = InquiryMessageImage.objects.order_by("pk").first()
        answers += [self.client.get(self.url(), secure=True),
                    self.client.get(f"/v1/sites/{self.site_id}/inquiries/conversations/", secure=True)]
        self.files.fail = {"get", "put", "delete"}
        answers += [self.send_picture(key="pic-key-0003"),
                    self.client.get(f"/v1/sites/{self.site_id}/inquiries/messenger/images/{image.public_id}/",
                                    secure=True)]
        pictures.discard([image.pk])
        secrets = [key for key in self.files.files] + ["inquiries/messenger-images", PAGE_TOKEN, "blob.vercel"]
        texts = [a.content.decode() for a in answers] + records
        texts += [repr(e.detail) for e in AccountAuditEvent.objects.all()]
        texts += [repr(list(InquiryReply.objects.values()))]
        outgoing = repr([(s["path"], s["form"], s["files"]["filedata"][0]) for s in self.meta.sends])
        for secret in secrets:
            for text in texts:
                self.assertNotIn(secret, text)
        for secret in (self.files.files.keys() | {"inquiries/messenger-images", "blob.vercel"}):
            self.assertNotIn(secret, outgoing)
        self.assertNotIn("psid-1", "".join(records))

    def test_the_same_key_twice_sends_once_and_keeps_one_file(self):
        first = self.send_picture().json()
        self.assertEqual(self.send_picture().json(), first)
        self.assertEqual((len(self.meta.sends), len(self.files.files), InquiryMessageImage.objects.count()), (1, 1, 1))

    def test_the_key_is_claimed_before_the_call(self):
        seen = []
        self.meta.script = [lambda send: seen.append(self.send_picture().json()) or None]
        self.send_picture()
        self.assertEqual((seen[0]["state"], len(self.meta.sends), len(self.files.files)), ("sending", 1, 1))

    def test_two_requests_with_one_key_at_once_keep_one_file(self):
        account = InquiryConnection.objects.get().site.account
        self.send_picture()
        with self.captureOnCommitCallbacks(execute=True):
            code, data = messenger_inbox.reply_picture(
                self.site, account, self.conversation, upload(), "pic-key-0001")
        self.assertEqual((code, data["state"], len(self.meta.sends)), ("ok", "sent", 1))
        self.assertEqual((len(self.files.files), InquiryMessageImage.objects.count()), (1, 1))

    def test_a_timeout_is_never_sent_again_and_the_echo_finds_the_message(self):
        self.meta.script = [TimeoutError()]
        first = self.send_picture().json()
        self.assertEqual((first["state"], first["error_code"]), ("failed", "provider_down"))
        self.assertEqual(self.send_picture().json(), first)
        self.assertEqual(len(self.meta.sends), 1)
        self.echo()
        message = self.message()  # still one message
        self.assertEqual((message.external_id, message.delivery_state, message.error_code), ("m_pic_1", "sent", ""))
        self.assertEqual(InquiryReply.objects.get().state, "sent")
        self.assertEqual(self.send_picture().json()["state"], "sent")
        self.echo()  # Meta retries
        self.assertEqual(InquiryMessage.objects.filter(direction="out").count(), 1)

    def test_the_echo_before_the_result_and_then_no_answer(self):
        def echo_then_fail(send):
            self.echo()
            return TimeoutError()

        self.meta.script = [echo_then_fail]
        self.assertEqual(self.send_picture().json()["state"], "sent")
        self.assertEqual((self.message().external_id, self.message().delivery_state), ("m_pic_1", "sent"))

    def test_the_echo_before_a_good_result(self):
        self.meta.script = [lambda send: self.echo() or None]
        self.assertEqual(self.send_picture().json()["state"], "sent")
        self.assertEqual(self.message().external_id, "m_pic_1")

    def test_an_echo_without_the_tag_before_the_result_keeps_one_message(self):
        def plain_echo(send):
            with self.captureOnCommitCallbacks(execute=True):
                self.hook(event(psid="psid-1", mid="m_pic_1", text=None, echo=True, attachments=["image"]))

        self.meta.script = [plain_echo]
        self.send_picture()
        message = self.message()
        self.assertEqual(InquiryMessageImage.objects.get().message_id, message.pk)
        self.assertEqual(len(self.files.files), 1)

    def test_a_tag_of_another_customer_is_not_taken(self):
        self.meta.script = [TimeoutError()]
        self.send_picture()
        self.person(2)
        self.echo(mid="m_other", psid="psid-2")
        self.assertEqual(InquiryReply.objects.get().state, "failed")

    def later(self):
        with self.captureOnCommitCallbacks(execute=True):
            return pictures.settle_dead_replies(timezone.now() + timedelta(minutes=5))

    def test_a_worker_that_died_before_the_call_is_settled_and_nothing_is_sent_again(self):
        with mock.patch.object(messenger, "send_image", side_effect=Crash), self.assertRaises(Crash):
            self.send_picture()
        self.assertEqual(self.send_picture().json()["state"], "sending")
        self.assertEqual(pictures.settle_dead_replies(timezone.now()), 0)  # a live call is left alone
        self.assertEqual(self.later(), 1)
        row = InquiryReply.objects.get()
        self.assertEqual((row.state, row.error_code, self.message().delivery_state), ("failed", "provider_down", "failed"))
        self.assertEqual((self.send_picture().json()["state"], self.meta.sends), ("failed", []))

    def test_a_worker_that_died_after_the_call_is_settled_and_the_echo_corrects_it(self):
        with mock.patch.object(pictures, "finish_reply", side_effect=Crash), self.assertRaises(Crash):
            self.send_picture()
        self.later()
        self.assertEqual(InquiryReply.objects.get().state, "failed")
        self.assertEqual((self.send_picture().json()["state"], len(self.meta.sends)), ("failed", 1))
        self.echo()
        self.assertEqual((InquiryReply.objects.get().state, self.message().delivery_state), ("sent", "sent"))

    def test_metas_refusals(self):
        for n, (answer, state, code) in enumerate((
            ((400, {"error": {"code": 10, "error_subcode": 2018278}}), "blocked_window", "window_closed"),
            ((400, {"error": {"code": 613}}), "blocked_rate", "rate_limited"),
            ((400, {"error": {"code": 368}}), "failed", "bad_response"),
            ((400, {"error": {"code": 190}}), "failed", "token_invalid"),
        )):
            self.meta.script = [answer]
            data = self.send_picture(key=f"pic-key-{n:04d}").json()
            self.assertEqual((data["state"], data["error_code"]), (state, code))
        self.assertEqual(InquiryConnection.objects.get().status, InquiryConnection.INVALID)

    def test_no_send_slot_saves_nothing(self):
        with mock.patch("apps.inquiries.limiter.acquire", lambda pk: False):
            data = self.send_picture().json()
        self.assertEqual((data["state"], data["error_code"]), ("blocked_rate", "rate_limited"))
        self.nothing_saved()

    def test_a_closed_window_saves_and_sends_nothing(self):
        InquiryConversation.objects.update(last_inbound_at=timezone.now() - timedelta(hours=25))
        data = self.send_picture().json()
        self.assertEqual((data["state"], data["error_code"]), ("blocked_window", "window_closed"))
        self.nothing_saved()

    def test_the_picture_switch_off_saves_and_sends_nothing(self):
        with override_settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            response = self.send_picture()
            self.assertEqual((response.status_code, response.json()["error"]["code"], response.json()["error"]["message"]),
                             (409, "pictures_off", "Sending pictures is turned off."))
            self.assertIs(self.client.get(self.url(), secure=True).json()["messenger_image_available"], False)
        self.nothing_saved()
        self.assertFalse(InquiryReply.objects.exists())

    def test_a_closed_conversation_and_a_bad_file_and_key_save_nothing(self):
        response = self.send_picture(image=upload(b"nonsense"))
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "invalid"))
        self.assertEqual(self.send_picture(key="no").status_code, 422)
        InquiryConversation.objects.update(status="closed")
        self.assertEqual(self.send_picture().json()["error"]["code"], "closed")
        self.nothing_saved()

    def test_no_private_store_is_503_and_nothing_is_left(self):
        self.files.fail = {"put"}
        response = self.send_picture()
        self.assertEqual((response.status_code, response.json()["error"]["code"], response.json()["error"]["message"]),
                         (503, "pictures_unavailable", "We could not save the picture. Try again."))
        self.nothing_saved()

    @override_settings(INQUIRY_SMS_ENABLED=True, SMS_GATEWAY_ENABLED=True)
    def test_a_picture_reply_on_an_sms_and_a_distributor_conversation_is_refused_and_saves_nothing(self):
        member = Member.objects.create(site=self.site, mobile="+639171234567")
        common = {"site": self.site, "provider": InquiryConversation.SMS, "stores_history": True}
        InquiryConversation.objects.create(external_id="sm_" + "a" * 24, contact_mobile="+639170000001", **common)
        InquiryConversation.objects.create(external_id="sm_" + "b" * 24, contact_mobile="+639170000002",
                                           member=member, **common)
        response = self.send_picture("sm_" + "a" * 24)
        self.assertEqual((response.status_code, response.json()["error"]["message"]),
                         (422, "Pictures can be sent on Messenger only."))
        self.assertEqual(self.send_picture("sm_" + "b" * 24, key="pic-key-0002").status_code, 404)
        self.nothing_saved()

    def test_the_owner_sees_the_picture_and_nobody_else(self):
        self.send_picture()
        image = InquiryMessageImage.objects.get()
        url = f"/v1/sites/{self.site_id}/inquiries/messenger/images/{image.public_id}/"
        response = self.client.get(url, secure=True)
        self.assertEqual((response.status_code, response["Content-Type"], response.content),
                         (200, "image/png", self.files.files[image.storage_key]))
        self.assertEqual((response["Cache-Control"], response["X-Content-Type-Options"]), ("no-store", "nosniff"))
        other = url.replace(image.public_id, "imi_" + "0" * 20)
        self.assertEqual(self.client.get(other, secure=True).status_code, 404)
        self.files.fail = {"get"}
        response = self.client.get(url, secure=True)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "pictures_unavailable"))
        self.files.fail = set()
        with mock.patch("apps.inquiries.api_owner.picture_schema_exists", lambda: False):
            self.assertEqual(self.client.get(url, secure=True).status_code, 404)

    def test_another_store_cannot_open_or_send(self):
        self.send_picture()
        image = InquiryMessageImage.objects.get()
        ben = self.other_client()
        ben_site = self.create_site(client=ben, subdomain="bens-store")["id"]
        base = f"/v1/sites/{ben_site}/inquiries/messenger/images/{image.public_id}/"
        self.assertEqual(ben.get(base, secure=True).status_code, 404)
        mine = f"/v1/sites/{self.site_id}/inquiries/messenger/images/{image.public_id}/"
        self.assertEqual(ben.get(mine, secure=True).status_code, 404)
        self.assertEqual(self.send_picture(client=ben, site_id=ben_site, key="pic-key-0002").status_code, 404)
        self.assertEqual(self.send_picture(client=ben, key="pic-key-0003").status_code, 404)
        self.assertEqual(len(self.meta.sends), 1)

    def test_a_reply_is_at_most_1999_on_messenger(self):
        url = self.url() + "reply/"
        self.assertEqual(self.post(url, {"text": "x" * 2000, "idempotency_key": "key-00000001"}).status_code, 422)
        response = self.post(url, {"text": "x" * 1999, "idempotency_key": "key-00000002"})
        self.assertEqual(response.json()["state"], "sent", response.content)
        self.assertEqual(len(self.meta.sends[-1]["message"]["text"]), 1999)
        self.assertEqual(messenger.MAX_TEXT, 1999)

    def test_a_broadcasts_picture_message_shows_its_id_and_never_answers(self):
        message, _ = self.picture_message(self.conversation)
        image = InquiryMessageImage.objects.get()
        InquiryMessageImage.objects.update(message=None)
        broadcast = InquiryBroadcast.objects.create(
            site=self.site, created_by=self.site.account, connection=self.row, page_id=PAGE_A, text="",
            request_id="req-00000001", state=InquiryBroadcast.FINISHED, image=image)
        InquiryBroadcastRecipient.objects.create(
            broadcast=broadcast, position=1, conversation=self.conversation, picture_message=message)
        data = self.client.get(self.url(), secure=True).json()
        self.assertEqual(data["messages"][-1]["image_id"], image.public_id)
        [row] = stored.list_items(self.site)[0]
        self.assertIs(row["answered"], False)


class UploadOnceTests(PictureCase):
    """The pieces Broadcast and Schedule use."""

    def test_one_upload_then_sends_by_its_id_and_the_id_is_never_logged(self):
        image = pictures.save(self.site, pictures.clean(upload()))
        with self.assertLogs("apps", level="DEBUG") as logs:
            logging.getLogger("apps.test").debug("start")
            for psid in ("psid-1", "psid-2"):
                result = pictures.upload_once(image, PAGE_A, PAGE_TOKEN)
                self.assertEqual((result.code, result.value), ("ok", "att-1"))
                sent = pictures.send_by_id(PAGE_A, PAGE_TOKEN, psid, image, tag="bc:x:1:p")
                self.assertEqual(sent.code, "ok")
        self.assertEqual(InquiryMessageImage.objects.get().meta_attachment_id, "att-1")
        [uploaded] = self.meta.uploads
        self.assertEqual(uploaded["files"]["filedata"][1:], (self.files.files[image.storage_key], "image/png"))
        self.assertEqual(uploaded["timeout"], 30)
        self.assertEqual([(s["files"], s["form"]["messaging_type"], s["message"]) for s in self.meta.sends], [
            (None, "UPDATE", {"attachment": {"type": "image", "payload": {"attachment_id": "att-1"}},
                              "metadata": "bc:x:1:p"})] * 2)
        self.assertNotIn("att-1", "".join(logs.output))

    def test_an_unreadable_file_is_not_uploaded(self):
        image = pictures.save(self.site, pictures.clean(upload()))
        self.files.fail = {"get"}
        with self.assertRaises(private_files.StoreError):
            pictures.upload_once(image, PAGE_A, PAGE_TOKEN)
        self.assertEqual(self.meta.uploads, [])


class MultipartTests(SimpleTestCase):
    def test_the_request_meta_gets(self):
        answer = mock.MagicMock()
        answer.__enter__.return_value.status = 200
        answer.__enter__.return_value.read.return_value = b"{}"
        with mock.patch("urllib.request.urlopen", return_value=answer) as urlopen:
            messenger._transport("POST", "/1/messages", form={"recipient": '{"id": "2"}'}, token="t", timeout=30,
                                 files={"filedata": ("picture.png", b"\x89PNG-bytes", "image/png")})
        request = urlopen.call_args.args[0]
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 30)
        kind, boundary = request.get_header("Content-type").split("; boundary=")
        self.assertEqual(kind, "multipart/form-data")
        parsed = BytesParser(policy=default).parsebytes(
            f"Content-Type: {request.get_header('Content-type')}\r\n\r\n".encode() + request.data)
        parts = {p.get_param("name", header="content-disposition"): p for p in parsed.iter_parts()}
        self.assertEqual(sorted(parts), ["filedata", "recipient"])
        self.assertEqual(parts["recipient"].get_payload(decode=True), b'{"id": "2"}')
        self.assertEqual((parts["filedata"].get_filename(), parts["filedata"].get_content_type(),
                          parts["filedata"].get_payload(decode=True)), ("picture.png", "image/png", b"\x89PNG-bytes"))
        self.assertEqual(request.data.count(boundary.encode()), 3)


@PICTURE_ON
class ReviewerPictureTests(ReviewerCase):
    def test_a_reviewer_session_cannot_open_or_send_a_picture(self):
        files = use_memory_store(self)
        client = self.signed_in_client()
        base = f"/v1/sites/{self.site.public_id}/inquiries/"
        response = client.post(base + "conversations/fm_" + "0" * 24 + "/reply-image/",
                               data={"idempotency_key": "pic-key-0001", "image": upload()}, secure=True,
                               HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(client.get(base + "messenger/images/imi_" + "0" * 20 + "/", secure=True).status_code, 403)
        self.assertEqual(files.files, {})


@PICTURE_ON
@override_settings(INQUIRY_SMS_ENABLED=False, SMS_GATEWAY_ENABLED=False)
class TemplateGateTests(PictureCase):
    def test_templates_answer_with_sms_off_while_messenger_is_on(self):
        url = f"/v1/sites/{self.site_id}/inquiries/sms/templates/"
        response = self.post(url, {"shortcut": "hi", "message": "Hello #{FIRST_NAME}"})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(self.client.get(url, secure=True).json()["templates"]), 1)
        with override_settings(INQUIRY_MESSENGER_ENABLED=False):
            self.assertEqual(self.client.get(url, secure=True).status_code, 404)
