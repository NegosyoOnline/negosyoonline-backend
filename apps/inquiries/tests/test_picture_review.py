"""One test group per finding of the picture security review (z8uq9n1h19, E1-REVIEW-REPORT). Meta and the private
store are fakes."""
import io
import threading
from datetime import timedelta
from unittest import mock

from django.utils import timezone
from PIL import Image

from apps.accounts.tests.base import ORIGIN
from apps.common.errors import ApiError
from apps.inquiries import broadcast, broadcast_schedule, pictures, tasks
from apps.inquiries.models import InquiryConversation, InquiryMessage, InquiryMessageImage, InquiryReply
from apps.inquiries.tests.picture_base import PictureCase, picture, upload
from apps.inquiries.tests.test_broadcast_picture_send import SendCase


def dead_reply(case, *, age=timedelta(minutes=5)):
    """A picture reply whose worker died during the call."""
    case.meta.script = [SystemExit()]
    with case.assertRaises(SystemExit):
        case.send_picture()
    InquiryReply.objects.update(created_at=timezone.now() - age)
    return InquiryReply.objects.get()


class DeadReplyTests(PictureCase):
    def test_the_tick_settles_it(self):
        dead_reply(self)
        tasks.broadcast_tick()
        self.assertEqual(InquiryReply.objects.get().state, InquiryReply.FAILED)

    def test_also_without_a_broadcast_schema_and_when_the_other_parts_fail(self):
        for name, patch in (
            ("no schema", mock.patch.object(broadcast, "broadcast_schema_exists", lambda: False)),
            ("tick fails", mock.patch.object(broadcast, "tick", side_effect=RuntimeError())),
            ("start fails", mock.patch.object(broadcast_schedule, "start_due", side_effect=RuntimeError())),
        ):
            with self.subTest(name):
                InquiryReply.objects.all().delete()
                dead_reply(self)
                with patch:
                    tasks.broadcast_tick()
                self.assertEqual(InquiryReply.objects.get().state, InquiryReply.FAILED)


class CleanTests(PictureCase):
    def cleaned(self, content, content_type="image/png"):
        return pictures.clean(upload(content, content_type=content_type))

    def refused(self, content, content_type):
        with self.assertRaises(ApiError) as caught:
            self.cleaned(content, content_type)
        return caught.exception.message

    def test_webp_has_its_own_limit_of_16_megapixels_and_the_same_words(self):
        words = "That picture has too many pixels. Use a smaller one."
        self.assertEqual(self.refused(picture("WEBP", (4001, 4000)), "image/webp"), words)
        self.assertEqual(self.cleaned(picture("WEBP", (4000, 4000)), "image/webp").width, 2048)

    def test_jpeg_and_png_keep_40_megapixels_judged_on_the_original_size(self):
        for fmt, kind in (("JPEG", "image/jpeg"), ("PNG", "image/png")):
            with self.subTest(fmt):
                self.assertEqual(self.refused(picture(fmt, (8001, 5000)), kind),
                                 "That picture has too many pixels. Use a smaller one.")

    def test_a_large_jpeg_is_decoded_small_and_still_comes_out_at_the_full_long_side(self):
        for size, out in (((5000, 3000), (2048, 1229)), ((3000, 5000), (1229, 2048)), ((8192, 4096), (2048, 1024)),
                          ((2500, 100), (2048, 82))):
            with self.subTest(size=size):
                made = self.cleaned(picture("JPEG", size), "image/jpeg")
                self.assertEqual((made.width, made.height), out)
        seen = []
        real = Image.Image.thumbnail

        def note(image, *args, **kwargs):
            seen.append(image.size)
            return real(image, *args, **kwargs)

        with mock.patch.object(Image.Image, "thumbnail", note):
            self.cleaned(picture("JPEG", (6000, 4000)), "image/jpeg")
        self.assertEqual(seen[0], (3000, 2000))

    def test_the_picture_is_shrunk_before_it_is_turned_or_converted(self):
        exif = Image.Exif()
        exif[0x0112] = 6
        made = self.cleaned(picture("JPEG", (4000, 3000), exif=exif.tobytes()), "image/jpeg")
        self.assertEqual((made.width, made.height), (1536, 2048))
        order = []
        for name in ("thumbnail", "convert"):
            real = getattr(Image.Image, name)

            def note(image, *args, _real=real, _name=name, **kwargs):
                order.append((_name, image.size))
                return _real(image, *args, **kwargs)

            patcher = mock.patch.object(Image.Image, name, note)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cleaned(picture("PNG", (4000, 3000)))
        self.assertEqual(order[0][0], "thumbnail")
        self.assertTrue(all(max(size) <= 2048 for name, size in order[1:]))

    def test_one_picture_is_decoded_at_a_time(self):
        running, most, gate = [], [], threading.Lock()
        real = pictures._encode

        def slow(*args, **kwargs):
            with gate:
                running.append(1)
                most.append(len(running))
            threading.Event().wait(0.05)
            with gate:
                running.pop()
            return real(*args, **kwargs)

        content = picture()
        with mock.patch.object(pictures, "_encode", slow):
            threads = [threading.Thread(target=self.cleaned, args=(content,)) for _ in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(max(most), 1)

    def test_a_16_bit_grey_png_keeps_its_grey(self):
        for size in ((40, 20), (3000, 1500)):
            with self.subTest(size=size):
                buffer = io.BytesIO()
                Image.new("I;16", size, 32768).save(buffer, "PNG")
                made = self.cleaned(buffer.getvalue())
                shade = Image.open(io.BytesIO(made.content)).convert("RGB").getpixel((5, 5))
                self.assertEqual(shade, (128, 128, 128))


class LateResultTests(PictureCase):
    def unanswered(self):
        self.meta.script = [TimeoutError()]
        self.send_picture()
        return InquiryReply.objects.get()

    def settle(self, reply):
        pictures.finish_reply(reply.pk, "ok", "m_late")
        self.conversation.refresh_from_db()

    def test_a_late_result_leaves_a_newer_customer_message_unread(self):
        reply = self.unanswered()
        later = timezone.now() + timedelta(minutes=1)
        InquiryConversation.objects.filter(pk=self.conversation.pk).update(
            unread=True, last_inbound_at=later, last_message_at=later)
        self.settle(reply)
        self.assertEqual((self.conversation.unread, self.conversation.last_message_at), (True, later))

    def test_it_clears_unread_when_nothing_was_written_since(self):
        reply = self.unanswered()
        InquiryConversation.objects.filter(pk=self.conversation.pk).update(unread=True)
        before = self.conversation.last_message_at
        self.settle(reply)
        self.assertFalse(self.conversation.unread)
        self.assertGreater(self.conversation.last_message_at, before)


class SaveFailureTests(PictureCase):
    def put_then_fail(self):
        real = self.files.put

        def put(*args):
            real(*args)
            raise TimeoutError()

        return mock.patch.object(self.files, "put", put)

    def test_a_file_whose_answer_was_lost_is_deleted(self):
        with self.put_then_fail():
            response = self.send_picture()
        self.assertEqual(response.status_code, 503)
        self.assertEqual((self.files.files, InquiryMessageImage.objects.count()), ({}, 0))

    def test_or_its_row_stays_for_the_daily_rule(self):
        self.files.fail = {"delete"}
        with self.put_then_fail():
            self.assertEqual(self.send_picture().status_code, 503)
        self.assertEqual((len(self.files.files), InquiryMessageImage.objects.count()), (1, 1))


class DiscardTests(PictureCase):
    def test_it_stops_at_the_first_store_failure_and_keeps_the_rows(self):
        for n in range(3):
            self.picture_message(self.conversation)
        ids = list(InquiryMessageImage.objects.values_list("pk", flat=True))
        InquiryMessageImage.objects.update(message=None)
        calls = []

        def fail(key):
            calls.append(key)
            raise TimeoutError()

        with mock.patch.object(self.files, "delete", fail):
            self.assertEqual(pictures.discard(ids), 0)
        self.assertEqual((len(calls), InquiryMessageImage.objects.count()), (1, 3))
        self.assertEqual(pictures.discard(ids), 3)


class TakeMidTests(PictureCase):
    def test_an_untagged_echo_stored_at_the_same_moment_wins_without_a_500(self):
        real = pictures._held
        seen = []

        def late(*args):
            found = real(*args)
            if seen:
                return found
            seen.append(1)
            InquiryMessage.objects.create(site=self.site, conversation=self.conversation, direction="out",
                                          sender_kind="owner", body="", external_id="m_pic_1")
            return found

        with mock.patch.object(pictures, "_held", late):
            response = self.send_picture()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(InquiryReply.objects.get().state, InquiryReply.SENT)
        out = InquiryMessage.objects.filter(direction="out")
        self.assertEqual([(m.external_id, m.picture is not None) for m in out], [("m_pic_1", True)])


class BroadcastEchoRaceTests(SendCase):
    def test_a_broadcasts_tagged_echo_takes_the_message_that_won(self):
        person = self.person(1)
        row = self.start_picture(text="Sale")
        real = InquiryMessage.objects.filter
        done = []

        def raced(*args, **kwargs):
            if kwargs.get("external_id") == "m_echo" and not done:  # it is not there yet, then it is
                done.append(InquiryMessage.objects.create(
                    site=self.site, conversation=person, direction="out", sender_kind="owner", body="",
                    external_id="m_echo"))
                return real(pk__in=[])
            return real(*args, **kwargs)

        def answer(send):
            with mock.patch.object(InquiryMessage.objects, "filter", raced):
                self.echo_picture(send, "m_echo")

        self.meta.script = [answer]
        self.drain(row)
        self.assertEqual(InquiryMessage.objects.filter(external_id="m_echo").count(), 1)
        self.finished(row, ("sent", "", "sent"))


class BadInputTests(PictureCase):
    def test_an_image_id_that_is_not_one_is_404(self):
        for bad in ("%00", "imi_x%00", "imi_" + "a" * 21):
            response = self.client.get(f"/v1/sites/{self.site_id}/inquiries/messenger/images/{bad}/", secure=True)
            self.assertEqual(response.status_code, 404, bad)

    def test_a_body_that_cannot_be_read_is_400(self):
        self.client.raise_request_exception = False
        for name, kind, body in bodies():
            with self.subTest(name):
                response = self.client.generic(
                    "POST", self.url() + "reply-image/", body, content_type=kind, secure=True, HTTP_ORIGIN=ORIGIN)
                self.assertEqual((response.status_code, response.json()["error"]["code"]),
                                 (400, "invalid_request"), response.content)


def bodies():
    """Multipart bodies Django refuses to parse."""
    part = b'--b\r\nContent-Disposition: form-data; name="f%d"; filename="a"\r\n\r\n1\r\n'
    big = b'--b\r\nContent-Disposition: form-data; name="text"\r\n\r\n' + b"x" * 2_700_000 + b"\r\n--b--\r\n"
    return (("no boundary", "multipart/form-data", b"abc"),
            ("too many files", "multipart/form-data; boundary=b", b"".join(part % i for i in range(101)) + b"--b--\r\n"),
            ("a very large field", "multipart/form-data; boundary=b", big))
