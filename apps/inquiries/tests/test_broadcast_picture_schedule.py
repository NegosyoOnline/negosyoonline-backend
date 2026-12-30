"""Schedule with a picture (z8uq9n1h19, plan sections 1, 10.1 and 10.5). Meta and the private store are fakes."""
import json
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.db import IntegrityError
from django.utils import timezone

from apps.accounts.tests.base import ORIGIN
from apps.inquiries import broadcast, broadcast_schedule, pictures, tasks
from apps.inquiries.models import InquiryBroadcast, InquiryBroadcastRecipient, InquiryMessageImage
from apps.inquiries.tests.broadcast_picture_base import PictureBroadcastCase
from apps.inquiries.tests.picture_base import picture, upload


class ScheduleCase(PictureBroadcastCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.base = self.url + "scheduled/"

    def when(self, **delta):
        return (timezone.now() + timedelta(**(delta or {"minutes": 20}))).isoformat()

    def multipart(self, url, data, client=None):
        with self.captureOnCommitCallbacks(execute=True):
            return (client or self.client).post(url, data=data, secure=True, HTTP_ORIGIN=ORIGIN)

    def schedule(self, key="sch-00000001", text="Sale", at=None, image=None, **delta):
        data = {"request_id": key, "scheduled_at": at or self.when(**delta),
                "image": upload() if image is None else image}
        if text is not None:
            data["text"] = text
        return self.multipart(self.base + "picture/", data)

    def scheduled(self, **kwargs):
        response = self.schedule(**kwargs)
        self.assertEqual(response.status_code, 201, response.content)
        return InquiryBroadcast.objects.get(public_id=response.json()["id"])

    def text_only(self, text="Words"):
        response = self.post(self.base, {"request_id": "sch-txt-0001", "scheduled_at": self.when(), "text": text})
        self.assertEqual(response.status_code, 201, response.content)
        return InquiryBroadcast.objects.get(public_id=response.json()["id"])

    def edit(self, row, **data):
        with self.captureOnCommitCallbacks(execute=True):
            return self.send("patch", f"{self.base}{row.public_id}/", data)

    def replace(self, row, image=None, **data):
        data["image"] = upload(picture(color=(0, 90, 0))) if image is None else image
        return self.multipart(f"{self.base}{row.public_id}/picture/", data)

    def cancel(self, row):
        with self.captureOnCommitCallbacks(execute=True):
            return self.post(f"{self.base}{row.public_id}/cancel/")

    def tick(self, row, **delta):
        with self.later(**(delta or {"minutes": 21})), self.captureOnCommitCallbacks(execute=True):
            tasks.broadcast_tick()
        row.refresh_from_db()
        return row

    def only_file(self, row):
        row.refresh_from_db()
        self.assertEqual(InquiryMessageImage.objects.get(), row.image)
        self.assertEqual(list(self.files.files), [row.image.storage_key])


class CreateTests(ScheduleCase):
    def test_a_picture_with_or_without_text_is_kept_and_nothing_is_uploaded(self):
        row = self.scheduled()
        self.assertEqual((row.state, row.text, row.size, self.meta.calls), ("scheduled", "Sale", 0, []))
        self.only_file(row)
        other = self.scheduled(key="sch-00000002", text=None)
        self.assertEqual(other.text, "")
        data = self.client.get(f"{self.url}{other.public_id}/", secure=True).json()
        self.assertEqual(data["image_id"], other.image.public_id)

    def test_every_refusal_saves_nothing(self):
        for kwargs, code in (
            (dict(minutes=5), "too_soon"), (dict(days=31), "too_far"), (dict(at="nonsense"), "invalid"),
            (dict(text="x" * 2000), "invalid"), (dict(key="short"), "invalid"),
            (dict(image=upload(b"nope")), "invalid"), (dict(image=""), "invalid"),
        ):
            with self.subTest(code=code, kwargs=sorted(kwargs)):
                response = self.schedule(**kwargs)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, code), response.content)
                self.nothing_stored()

    def test_the_switch_off_refuses_and_saves_nothing(self):
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            response = self.schedule()
        self.assertEqual(response.json()["error"]["code"], "pictures_off")
        self.nothing_stored()

    def test_a_full_schedule_saves_nothing(self):
        with mock.patch.object(broadcast_schedule, "MAX_SCHEDULED", 0):
            self.assertEqual(self.schedule().json()["error"]["code"], "schedule_limit")
        self.nothing_stored()

    def test_the_same_request_id_with_another_picture_keeps_the_first_file(self):
        row = self.scheduled()
        again = self.schedule(image=upload(picture(color=(1, 2, 3))))
        self.assertEqual((again.status_code, again.json()["id"]), (200, row.public_id))
        self.only_file(row)

    def test_a_lost_race_or_an_error_after_the_save_discards_the_new_file(self):
        self.client.raise_request_exception = False
        for error in (RuntimeError(), IntegrityError()):
            with mock.patch.object(broadcast, "_audit", side_effect=error):
                self.assertEqual(self.schedule().status_code, 500)
            self.nothing_stored()
            self.assertFalse(InquiryBroadcast.objects.exists())

    def test_the_limit_reached_after_the_save_discards_the_new_file(self):
        real = pictures.save

        def save_then_fill(site, cleaned):
            image = real(site, cleaned)
            self.text_only()
            return image

        with mock.patch.object(broadcast_schedule, "MAX_SCHEDULED", 1), \
                mock.patch.object(pictures, "save", save_then_fill):
            self.assertEqual(self.schedule().json()["error"]["code"], "schedule_limit")
        self.nothing_stored()


class EditTests(ScheduleCase):
    def test_replacing_the_picture_deletes_the_old_file_after_the_commit(self):
        row = self.scheduled()
        old = row.image.storage_key
        response = self.replace(row)
        self.assertEqual(response.status_code, 200, response.content)
        self.only_file(row)
        self.assertNotEqual(row.image.storage_key, old)
        self.assertEqual(response.json()["image_id"], row.image.public_id)

    def test_adding_a_picture_to_a_text_one_and_changing_its_text_and_time_together(self):
        row = self.text_only()
        later = self.when(hours=3)
        response = self.replace(row, text="", scheduled_at=later)
        self.assertEqual(response.status_code, 200, response.content)
        self.only_file(row)
        self.assertEqual((row.text, row.scheduled_at.isoformat()), ("", later))

    def test_a_refused_add_keeps_what_there_was(self):
        row = self.scheduled()
        for data, code in (({"image": upload(b"nope")}, "invalid"), ({"text": "x" * 2000}, "invalid"),
                           ({"scheduled_at": self.when(minutes=1)}, "too_soon"), ({"image": ""}, "invalid")):
            with self.subTest(data=sorted(data)):
                self.assertEqual(self.replace(row, **data).json()["error"]["code"], code)
                self.only_file(row)

    def test_adding_to_another_stores_or_a_started_row(self):
        row = self.scheduled()
        InquiryBroadcast.objects.filter(pk=row.pk).update(state="cancelled")
        response = self.replace(row)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "already_started"))
        self.assertEqual(InquiryMessageImage.objects.count(), 1)
        response = self.multipart(f"{self.base}ibc_{'a' * 20}/picture/", {"image": upload()})
        self.assertEqual(response.status_code, 404)

    def test_an_edit_racing_the_start_gets_409_and_the_new_file_is_discarded(self):
        self.person(1)
        row = self.scheduled()
        real = pictures.save

        def save_then_start(site, cleaned):
            image = real(site, cleaned)
            self.tick(InquiryBroadcast.objects.get(pk=row.pk))
            return image

        with mock.patch.object(pictures, "save", save_then_start):
            response = self.replace(row)
        self.assertEqual(response.json()["error"]["code"], "already_started")
        self.only_file(row)

    def test_the_switch_off_refuses_adding_and_replacing(self):
        row = self.scheduled()
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            response = self.replace(row)
        self.assertEqual(response.json()["error"]["code"], "pictures_off")
        self.only_file(row)

    def test_removing_the_picture_keeps_the_text_and_works_with_the_switch_off(self):
        row = self.scheduled()
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            response = self.edit(row, remove_picture=True)
        self.assertEqual((response.status_code, response.json()["image_id"]), (200, None), response.content)
        self.nothing_stored()

    def test_an_edit_that_would_leave_neither_is_refused(self):
        row = self.scheduled(text=None)
        response = self.edit(row, remove_picture=True)
        self.assertEqual(response.json()["error"]["fields"], {"text": ["Write a message or add a picture."]})
        self.only_file(row)
        self.assertEqual(self.edit(row, remove_picture=True, text="Now words").status_code, 200)
        self.nothing_stored()
        self.assertEqual(self.edit(row, text=" ").json()["error"]["fields"],
                         {"text": ["Write a message or add a picture."]})

    def test_the_text_may_be_emptied_while_a_picture_stays(self):
        row = self.scheduled()
        self.assertEqual(self.edit(row, text="").status_code, 200)
        self.only_file(row)

    def test_an_edit_without_remove_keeps_the_picture(self):
        row = self.scheduled()
        self.assertEqual(self.edit(row, text="Changed", scheduled_at=self.when(hours=2)).status_code, 200)
        self.only_file(row)

    def test_cancelling_deletes_the_picture_and_keeps_the_row(self):
        row = self.scheduled()
        first, second = self.cancel(row), self.cancel(row)
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual((first.json()["image_id"], second.json()["state"]), (None, "cancelled"))
        self.nothing_stored()
        self.assertTrue(InquiryBroadcast.objects.filter(pk=row.pk).exists())

    def test_a_picture_broadcast_can_still_be_cancelled_with_the_switch_off(self):
        row = self.scheduled()
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            self.assertEqual(self.cancel(row).status_code, 200)
        self.nothing_stored()

    def test_an_edit_that_does_not_commit_keeps_the_old_file(self):
        row = self.scheduled()
        self.client.raise_request_exception = False
        with mock.patch.object(broadcast, "_audit", side_effect=RuntimeError()):
            self.assertEqual(self.replace(row).status_code, 500)
            self.assertEqual(self.edit(row, remove_picture=True).status_code, 500)
        self.only_file(row)


class StartTests(ScheduleCase):
    def test_the_start_makes_picture_recipients_and_they_are_sent_picture_first(self):
        self.person(1)
        row = self.scheduled()
        self.tick(row)
        self.assertEqual((row.state, self.pictures(row)), ("waiting", [("waiting", "", "waiting")]))
        self.drain(row)
        self.assertEqual(self.meta.calls, ["upload", "picture", "text"])
        self.assertEqual(row.state, "finished")

    def test_off_when_due_ends_it_and_nobody_gets_anything(self):
        self.person(1)
        row = self.scheduled()
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            self.tick(row)
        self.assertEqual((row.state, row.end_reason, row.size, self.meta.calls),
                         ("ended", "picture_switched_off", 0, []))
        self.only_file(row)  # kept with the broadcast

    def test_off_when_due_leaves_a_text_one_to_start(self):
        self.person(1)
        row = self.text_only()
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            self.tick(row)
        self.assertEqual(row.state, "waiting")

    def test_a_scheduled_one_with_the_picture_removed_sends_the_text_alone(self):
        self.person(1)
        row = self.scheduled()
        self.edit(row, remove_picture=True)
        self.tick(row)
        self.drain(row)
        self.assertEqual(self.meta.calls, ["text"])


class ListTests(ScheduleCase):
    def test_the_list_latest_and_audience_say_whether_pictures_can_be_sent(self):
        row = self.scheduled()
        data = self.client.get(self.base, secure=True).json()
        self.assertEqual((data["messenger_image_available"], data["items"][0]["image_id"], data["items"][0]["partly"]),
                         (True, row.image.public_id, 0))
        self.assertTrue(self.client.get(self.url + "latest/", secure=True).json()["messenger_image_available"])
        self.assertTrue(self.audience()["messenger_image_available"])
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            self.assertFalse(self.client.get(self.base, secure=True).json()["messenger_image_available"])
            self.assertFalse(self.client.get(self.url + "latest/", secure=True).json()["messenger_image_available"])
            self.assertFalse(self.audience()["messenger_image_available"])
        self.assertFalse(broadcast.picture_available(reviewer_session=True))

    def test_the_thread_shows_the_broadcasts_picture_and_text(self):
        conversation = self.person(1)
        row = self.scheduled()
        self.tick(row)
        self.drain(row)
        data = self.client.get(
            f"/v1/sites/{self.site_id}/inquiries/conversations/{conversation.external_id}/", secure=True).json()
        sent = [m for m in data["messages"] if m["direction"] == "out"]
        self.assertEqual([(m.get("image_id"), m["attachments"], m["text"]) for m in sent],
                         [(row.image.public_id, ["image"], ""), (None, [], "Sale")])
        image = self.client.get(f"/v1/sites/{self.site_id}/inquiries/messenger/images/{row.image.public_id}/",
                                secure=True)
        self.assertEqual((image.status_code, image["Cache-Control"]), (200, "no-store"))

    def test_extreme_hand_made_cursors_are_422(self):
        import base64
        row = self.scheduled()
        for at in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"):
            for group in (0, 1):
                cursor = base64.urlsafe_b64encode(json.dumps([group, at, row.public_id]).encode()).decode()
                response = self.client.get(f"{self.base}?cursor={cursor}", secure=True)
                self.assertEqual((response.status_code, response.json()["error"]["code"]), (422, "invalid_cursor"), at)
