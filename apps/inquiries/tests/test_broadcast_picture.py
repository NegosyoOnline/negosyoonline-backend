"""Send now with a picture (z8uq9n1h19, plan section 10.1)."""
from unittest import mock

from django.db import IntegrityError

from apps.accounts.tests.base import ORIGIN
from apps.accounts.tests.test_reviewer_signin import ReviewerCase
from apps.inquiries import broadcast, pictures
from apps.inquiries.models import InquiryBroadcast, InquiryMessageImage
from apps.inquiries.tests.broadcast_picture_base import PictureBroadcastCase
from apps.inquiries.tests.picture_base import picture, upload


class CreatePictureTests(PictureBroadcastCase):
    def test_a_picture_and_a_text_make_one_broadcast_with_a_waiting_picture_per_person(self):
        self.people(2)
        row = self.start_picture()
        self.assertEqual((row.text, row.size, row.state), ("Sale", 2, "waiting"))
        self.assertEqual(self.pictures(row), [("waiting", "", "waiting")] * 2)
        self.assertEqual(list(self.files.files), [row.image.storage_key])
        self.assertEqual(self.meta.calls, [])  # nothing is sent or uploaded at confirm

    def test_a_picture_without_a_text_is_accepted(self):
        self.people(1)
        self.assertEqual(self.start_picture(text=None).text, "")

    def test_neither_picture_nor_text_is_refused_and_nothing_is_saved(self):
        self.people(1)
        response = self.confirm_picture(image="", text=None)
        self.assertEqual((response.status_code, response.json()["error"]["fields"]), (422, {"image": ["Choose a picture."]}))
        self.nothing_stored()

    def test_every_refusal_saves_nothing(self):
        listed = None
        self.assertEqual(self.confirm_picture(listed={"list_id": "0" * 32}).json()["error"]["code"], "list_expired")
        self.people(1)
        listed = self.audience()
        cases = [
            (dict(listed=listed, text="x" * 2000), "invalid"),
            (dict(listed=listed, key="short"), "invalid"),
            (dict(listed=listed, only=["fm_not_in_list"]), "invalid"),
            (dict(listed=listed, only=[]), "empty_audience"),
            (dict(listed=listed, all_except=[], only=[]), "invalid"),
            (dict(listed=listed, image=upload(b"not a picture")), "invalid"),
        ]
        for kwargs, code in cases:
            with self.subTest(code=code, kwargs=sorted(kwargs)):
                response = self.confirm_picture(**kwargs)
                self.assertEqual(response.json()["error"]["code"], code, response.content)
                self.nothing_stored()

    def test_a_field_that_is_not_a_json_array_of_refs_is_422(self):
        self.people(1)
        listed = self.audience()
        for value in ("{}", "[1]", "nope", '"fm_1"'):
            data = {"list_id": listed["list_id"], "request_id": "key-00000001", "image": upload(), "all_except": value}
            response = self.client.post(self.picture_url, data=data, secure=True, HTTP_ORIGIN=ORIGIN)
            self.assertEqual(response.status_code, 422, value)
        self.nothing_stored()

    def test_the_switch_off_refuses_and_saves_nothing(self):
        self.people(1)
        listed = self.audience()
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=False):
            response = self.confirm_picture(listed=listed)
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "pictures_off"))
        self.nothing_stored()

    def test_the_same_request_id_with_another_picture_answers_the_first_and_keeps_one_file(self):
        self.people(1)
        listed = self.audience()
        first = self.confirm_picture(listed=listed)
        again = self.confirm_picture(listed=listed, image=upload(picture(color=(0, 200, 0))))
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(first.json()["id"], again.json()["id"])
        self.assertEqual((InquiryMessageImage.objects.count(), len(self.files.files)), (1, 1))

    def test_a_lost_race_after_the_save_discards_the_new_file(self):
        self.people(1)
        listed = self.audience()
        with mock.patch.object(InquiryBroadcast.objects, "create", side_effect=IntegrityError()):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.confirm_picture(listed=listed)
        self.assertEqual(response.json()["error"]["code"], "broadcast_running")
        self.nothing_stored()

    def test_any_error_after_the_save_discards_the_new_file(self):
        self.people(1)
        listed = self.audience()
        self.client.raise_request_exception = False
        with mock.patch.object(broadcast, "_audit", side_effect=RuntimeError()):
            self.assertEqual(self.confirm_picture(listed=listed).status_code, 500)
        self.assertFalse(InquiryBroadcast.objects.exists())
        self.nothing_stored()

    def test_a_store_that_cannot_keep_the_file_is_503_and_no_broadcast(self):
        self.people(1)
        self.files.fail.add("put")
        response = self.confirm_picture()
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (503, "pictures_unavailable"))
        self.assertFalse(InquiryBroadcast.objects.exists())
        self.nothing_stored()

    def test_the_file_is_saved_before_any_row_is_locked(self):
        from django.db import connection
        self.people(1)
        seen = []
        real = pictures.save

        def save(*args):
            seen.append(connection.savepoint_ids[:])  # inside the test's own transaction: no further atomic block
            return real(*args)

        depth = len(connection.savepoint_ids)
        with mock.patch.object(pictures, "save", save):
            self.confirm_picture()
        self.assertEqual(len(seen[0]), depth)


class CreatePictureReviewerTests(ReviewerCase):
    def test_a_reviewer_is_refused_the_picture_route(self):
        with self.settings(INQUIRY_MESSENGER_IMAGE_ENABLED=True, INQUIRY_MESSENGER_BROADCAST_ENABLED=True):
            client = self.signed_in_client()
            url = f"/v1/sites/{self.site.public_id}/inquiries/messenger/broadcasts/picture/"
            response = client.post(url, data={"image": upload()}, secure=True, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(response.status_code, 403)
