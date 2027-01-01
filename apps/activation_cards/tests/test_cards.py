"""Activation cards through the owner's routes (ClickUp z8uq9n2uth). Made-up cards only."""
import logging
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone

from apps.accounts import retention as account_retention
from apps.activation_cards import services
from apps.activation_cards.checks import check_activation_cards
from apps.activation_cards.models import ActivationCard, ActivationCardEvent
from apps.activation_cards.tests.base import CardCase, load_cards, make_registration, pin_of
from apps.common import retention
from apps.pack import purge
from apps.pack import retention as pack_retention
from apps.pack.models import ImmutableRecordError, PackOrder, SanteRegistration
from apps.sites.models import Site

NONE_BLOCK = {"state": "none", "card_id": None, "id_number": None, "needed": True}


class HoldTests(CardCase):
    def test_start_holds_the_next_free_card_in_list_order(self):
        load_cards(self.site, 3)
        first, second = make_registration(self.site), make_registration(self.site)
        response = self.start(first)
        block = self.block(response)
        self.assertEqual(block, {"state": "held", "card_id": self.card(1).public_id, "id_number": "TEST-0001",
                                 "pin": pin_of(1), "free_left": 2, "needed": True})
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.block(self.start(second))["id_number"], "TEST-0002")
        self.assertTrue(self.card(1).held_by)
        self.assertIsNotNone(self.card(1).held_at)
        self.assertTrue(ActivationCardEvent.objects.filter(card=self.card(1), change="held").exists())

    def test_the_card_is_the_same_when_the_order_is_opened_again_and_opening_holds_nothing(self):
        load_cards(self.site, 2)
        reg = make_registration(self.site)
        url = f"pack/orders/{reg.pack_order.public_id}/"
        self.assertEqual(self.dash_get(url).json()["registration"]["activation_card"], {**NONE_BLOCK, "free_left": 2})
        self.assertFalse(ActivationCard.objects.filter(status="held").exists())
        self.start(reg)
        for _ in range(2):
            response = self.dash_get(url)
            self.assertEqual(response.json()["registration"]["activation_card"]["pin"], pin_of(1))
            self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(ActivationCard.objects.filter(status="held").count(), 1)

    def test_a_registration_that_already_holds_a_card_keeps_it_on_start(self):
        load_cards(self.site, 2)
        reg = make_registration(self.site)
        self.start(reg)
        SanteRegistration.objects.filter(pk=reg.pk).update(status="ready_to_register")
        row = self.dash_get("pack/registrations/").json()["registrations"][0]
        self.assertEqual((row["activation_card"]["state"], "pin" in row["activation_card"]), ("held", False))
        detail = self.dash_get(f"pack/orders/{reg.pack_order.public_id}/").json()["registration"]
        self.assertNotIn("pin", detail["activation_card"])  # not in registration: no PIN
        self.assertEqual(self.block(self.start(reg))["id_number"], "TEST-0001")
        self.assertEqual(ActivationCard.objects.filter(status="held").count(), 1)

    def test_start_succeeds_with_no_free_card(self):
        reg = make_registration(self.site)
        self.assertEqual(self.block(self.start(reg)), {**NONE_BLOCK, "free_left": 0})

    def test_needs_card_decides_whether_start_holds_one(self):
        load_cards(self.site, 1)
        with mock.patch.object(services, "needs_card", return_value=False):
            self.assertEqual(self.block(self.start(make_registration(self.site)))["state"], "none")

    def test_another_stores_cards_are_never_taken(self):
        other = self.other_site()[1]
        load_cards(other, 2)
        self.assertEqual(self.block(self.start(make_registration(self.site)))["state"], "none")
        self.assertEqual(ActivationCard.objects.filter(site=other, status="free").count(), 2)

    def test_the_database_allows_one_held_card_per_registration(self):
        load_cards(self.site, 2)
        reg = make_registration(self.site)
        self.start(reg)
        for n, change in ((2, {"status": "held", "registration": reg}), (2, {"status": "held"}),
                          (1, {"status": "free"}), (2, {"status": "used"}), (2, {"id_number": "TEST-0001"})):
            with self.subTest(change=change), self.assertRaises(IntegrityError), transaction.atomic():
                ActivationCard.objects.filter(pk=self.card(n).pk).update(**change)

    def test_the_history_is_append_only_and_holds_no_pin(self):
        load_cards(self.site, 1)
        self.start(make_registration(self.site))
        with self.assertRaises(ImmutableRecordError):
            ActivationCardEvent.objects.first().delete()
        with self.assertRaises(ImmutableRecordError):
            ActivationCardEvent.objects.all().delete()
        self.assertNotIn("TESTPIN", str(list(ActivationCardEvent.objects.values())))

    def test_the_pin_is_stored_encrypted_and_not_in_repr(self):
        load_cards(self.site, 1)
        card = self.card(1)
        self.assertNotIn(pin_of(1), str(card.__dict__))
        self.assertNotIn("TESTPIN", f"{card!r} {card}")

    def test_a_pin_that_cannot_be_read_does_not_break_the_registration(self):
        load_cards(self.site, 1)
        with override_settings(PAYMENT_CREDENTIALS_KEY=""):
            self.assertIsNone(self.block(self.start(make_registration(self.site)))["pin"])


class RegisteredTests(CardCase):
    def test_the_held_card_is_used_and_the_pin_is_hidden(self):
        load_cards(self.site, 2)
        reg = make_registration(self.site)
        self.start(reg)
        self.assertEqual(self.block(self.registered(reg)),
                         {"state": "used", "card_id": None, "id_number": "TEST-0001", "free_left": 1, "needed": True})
        card = self.card(1)
        self.assertEqual((card.status, card.registration_id), ("used", reg.pk))
        self.assertIsNotNone(card.used_at)
        detail = self.dash_get(f"pack/orders/{reg.pack_order.public_id}/")
        self.assertNotIn("TESTPIN", detail.content.decode())

    def test_without_a_card_the_staff_must_say_so(self):
        reg = make_registration(self.site)
        self.start(reg)
        body = self.error(self.registered(reg), 422, "invalid_success")
        self.assertIn("without_card", body["fields"])
        reg.refresh_from_db()
        self.assertEqual(reg.status, "in_registration")
        self.assertEqual(self.block(self.registered(reg, without_card=True))["state"], "none")

    def test_without_card_is_refused_while_a_card_is_held(self):
        load_cards(self.site, 1)
        reg = make_registration(self.site)
        self.start(reg)
        body = self.error(self.registered(reg, without_card=True), 422, "invalid_success")
        self.assertIn("without_card", body["fields"])
        reg.refresh_from_db()
        self.assertEqual((reg.status, self.card(1).status), ("in_registration", "held"))

    def test_a_refused_mark_registered_keeps_the_card_held(self):
        load_cards(self.site, 1)
        reg = make_registration(self.site)
        self.start(reg)
        self.assertEqual(self.registered(reg, assigned_username="alternate").status_code, 422)
        self.assertEqual(self.card(1).status, "held")


class CardRouteTests(CardCase):
    def in_registration(self, cards=3):
        load_cards(self.site, cards)
        reg = make_registration(self.site)
        self.start(reg)
        return reg

    def held(self, n):
        return {"card_id": self.card(n).public_id, "confirm": True}

    def test_get_a_card(self):
        reg = make_registration(self.site, "in_registration")
        load_cards(self.site, 1)
        response = self.act(reg, "card/")
        self.assertEqual(self.block(response)["pin"], pin_of(1))
        self.assertIn("no-store", response["Cache-Control"])
        self.error(self.act(reg, "card/"), 409, "card_held")

    def test_get_a_card_only_while_in_registration(self):
        load_cards(self.site, 1)
        self.error(self.act(make_registration(self.site), "card/"), 409, "wrong_status")
        self.assertEqual(self.card(1).status, "free")

    def test_not_working_sets_the_card_aside_and_holds_the_next(self):
        reg = self.in_registration()
        response = self.act(reg, "card/not-working/", self.held(1))
        block = self.block(response)
        self.assertEqual((block["id_number"], block["pin"]), ("TEST-0002", pin_of(2)))
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.card(1).status, "not_working")
        self.assertEqual(self.block(self.start(make_registration(self.site)))["id_number"], "TEST-0003")

    def test_not_working_and_put_back_need_the_held_card_and_confirm(self):
        reg = self.in_registration()
        for tail in ("card/not-working/", "card/put-back/"):
            self.error(self.act(reg, tail, self.held(2)), 409, "stale")
            self.error(self.act(reg, tail, {"card_id": "acd_00000000000000000000", "confirm": True}), 409, "stale")
            body = self.error(self.act(reg, tail, {"card_id": self.card(1).public_id}), 422, "invalid_confirm")
            self.assertIn("confirm", body["fields"])
        self.assertEqual((self.card(1).status, self.card(2).status), ("held", "free"))

    def test_not_working_only_while_in_registration(self):
        reg = self.in_registration()
        SanteRegistration.objects.filter(pk=reg.pk).update(status="needs_buyer_action")
        self.error(self.act(reg, "card/not-working/", self.held(1)), 409, "wrong_status")

    def test_put_back_frees_the_card_in_any_status(self):
        reg = self.in_registration()
        SanteRegistration.objects.filter(pk=reg.pk).update(status="needs_buyer_action")
        response = self.act(reg, "card/put-back/", self.held(1))
        self.assertEqual(self.block(response), {**NONE_BLOCK, "free_left": 3})
        self.assertIn("no-store", response["Cache-Control"])
        card = self.card(1)
        self.assertEqual((card.status, card.registration_id, card.held_at, card.held_by), ("free", None, None, ""))

    def test_the_summary_counts_and_lists_and_never_has_a_pin(self):
        reg = self.in_registration(4)
        self.act(reg, "card/not-working/", self.held(1))
        returned = make_registration(self.site)
        self.start(returned)
        PackOrder.objects.filter(pk=returned.pack_order_id).update(
            courier="lbc", tracking_number="LBC1", shipped_on=timezone.localdate(),
            shipment_recorded_at=timezone.now(), returned_at=timezone.now())
        summary = self.summary()
        self.assertEqual(set(summary), {"counts", "held", "not_working"})
        self.assertEqual(summary["counts"], {"free": 1, "held": 2, "used": 0, "not_working": 1})
        held = {item["id_number"]: item for item in summary["held"]}
        self.assertEqual((held["TEST-0002"]["needs_decision"], held["TEST-0003"]["needs_decision"]), (False, True))
        item = held["TEST-0002"]
        self.assertTrue(item.pop("since"))
        self.assertEqual(item, {
            "card_id": self.card(2).public_id, "id_number": "TEST-0002", "member_id": reg.member.public_id,
            "buyer_name": reg.member.full_name, "order_number": reg.pack_order.order_number, "needs_decision": False,
        })
        aside = summary["not_working"][0]
        self.assertEqual((aside["id_number"], aside["member_id"], aside["needs_decision"]),
                         ("TEST-0001", reg.member.public_id, False))
        self.assertNotIn("TESTPIN", str(summary))
        SanteRegistration.objects.filter(pk=reg.pk).update(status="registered")
        self.assertTrue({i["id_number"]: i for i in self.summary()["held"]}["TEST-0002"]["needs_decision"])
        ActivationCard.objects.filter(pk=self.card(1).pk).update(registration=None)
        aside = self.summary()["not_working"][0]
        self.assertEqual((aside["member_id"], aside["buyer_name"], aside["order_number"], aside["needs_decision"]),
                         (None, None, None, False))

    def test_restore_frees_a_not_working_card(self):
        reg = self.in_registration()
        card_id = self.card(1).public_id
        self.act(reg, "card/not-working/", self.held(1))
        url = self.url(f"activation-cards/{card_id}/restore/")
        self.error(self.post(url, {}), 422, "invalid_confirm")
        response = self.post(url, {"confirm": True})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["counts"]["not_working"], 0)
        card = self.card(1)
        self.assertEqual((card.status, card.registration_id, card.set_aside_at), ("free", None, None))
        self.error(self.post(url, {"confirm": True}), 409, "stale")

    def test_another_stores_card_cannot_be_restored(self):
        other = self.other_site()[1]
        load_cards(other, 1)
        ActivationCard.objects.filter(site=other).update(status="not_working")
        card_id = ActivationCard.objects.get(site=other).public_id
        self.error(self.post(self.url(f"activation-cards/{card_id}/restore/"), {"confirm": True}), 404, "not_found")
        self.assertEqual(ActivationCard.objects.get(site=other).status, "not_working")

    def test_no_pin_in_the_lists_or_the_logs(self):
        with self.assertLogs("", level="DEBUG") as logs:
            reg = self.in_registration()
            self.act(reg, "card/not-working/", self.held(1))
            self.error(self.act(reg, "card/"), 409, "card_held")
            cache.clear()
            answers = [self.dash_get("pack/registrations/?filter=all"), self.dash_get("pack/orders/"),
                       self.o("pack/registrations/"), self.o("pack/activation-cards/")]
            self.registered(reg)
            logging.getLogger("test").warning("end")
        for response in answers:
            self.assertEqual(response.status_code, 200, response.content)
            self.assertNotIn("TESTPIN", response.content.decode())
        self.assertNotIn("TESTPIN", "\n".join(logs.output))

    def test_the_sante_dashboard_routes(self):
        load_cards(self.site, 3)
        reg = make_registration(self.site)
        base = f"pack/registrations/{reg.member.public_id}/"
        started = self.o(base + "start/", state_version=reg.state_version)
        self.assertEqual(self.block(started)["pin"], pin_of(1))
        self.assertEqual(started["Cache-Control"], "no-store")
        detail = self.o(f"pack/orders/{reg.pack_order.public_id}/")
        self.assertEqual(detail.json()["registration"]["activation_card"]["pin"], pin_of(1))
        changed = self.o(base + "card/not-working/", card_id=self.card(1).public_id, confirm=True)
        self.assertEqual(self.block(changed)["id_number"], "TEST-0002")
        back = self.o(base + "card/put-back/", card_id=self.card(2).public_id, confirm=True)
        self.assertEqual(self.block(back)["state"], "none")
        cache.clear()
        self.assertEqual(self.block(self.o(base + "card/"))["id_number"], "TEST-0002")
        self.assertEqual(self.o("pack/activation-cards/").json()["counts"],
                         {"free": 1, "held": 1, "used": 0, "not_working": 1})
        restored = self.o(f"pack/activation-cards/{self.card(1).public_id}/restore/", confirm=True)
        self.assertEqual(restored.json()["counts"]["free"], 2)
        loaded = self.o("pack/activation-cards/load/", confirm=True,
                        csv="ID,PIN,Package,Status\nTEST-0009,TESTPIN-0009,TEST-PACK,Free\n")
        self.assertEqual(loaded.json()["added"], 1, loaded.content)
        self.assertIn("(Santé Dashboard)", self.card(2).held_by)

    def test_the_sante_dashboard_routes_are_closed_to_others(self):
        load_cards(self.site, 1)
        reg = make_registration(self.site, "in_registration")
        base = f"pack/registrations/{reg.member.public_id}/"
        for tail in (base + "card/", base + "card/not-working/", base + "card/put-back/", "pack/activation-cards/",
                     "pack/activation-cards/load/", f"pack/activation-cards/{self.card(1).public_id}/restore/"):
            for token in ("", self.buyer_token):
                with self.subTest(tail=tail, token=bool(token)):
                    response = self.o(tail, token=token)
                    self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(self.card(1).status, "free")

    def test_a_signed_out_dash_caller_gets_nothing(self):
        self.client.logout()
        self.client.cookies.clear()
        self.assertEqual(self.get(self.url("activation-cards/")).status_code, 401)

    def test_writes_share_the_pack_write_limit(self):
        cache.clear()
        with mock.patch("apps.pack.api_owner.WRITE_LIMIT", ("pack-write-acct", 1, 600)):
            url = self.url("activation-cards/load/")
            body = {"csv": "ID,PIN,Package,Status\nTEST-0001,TESTPIN-0001,P,Free\n"}
            self.assertEqual(self.post(url, body).status_code, 200)
            self.assertEqual(self.post(url, body).status_code, 429)

    def test_a_billing_only_store_is_refused(self):
        with mock.patch("apps.billing.services.position", return_value=mock.Mock(billing_only=True)):
            self.error(self.get(self.url("activation-cards/")), 403, "billing_only")
            self.error(self.o("pack/activation-cards/"), 403, "billing_only")


class SwitchOffTests(CardCase):
    def test_every_card_route_is_404(self):
        load_cards(self.site, 1)
        reg = make_registration(self.site, "in_registration")
        base = f"registrations/{reg.member.public_id}/"
        card_id = self.card(1).public_id
        data = {"card_id": card_id, "confirm": True, "csv": "ID"}
        with override_settings(ACTIVATION_CARDS_ENABLED=False):
            for method, tail in (("post", base + "card/"), ("post", base + "card/not-working/"),
                                 ("post", base + "card/put-back/"), ("get", "activation-cards/"),
                                 ("post", "activation-cards/load/"),
                                 ("post", f"activation-cards/{card_id}/restore/")):
                with self.subTest(tail=tail):
                    cache.clear()
                    response = self.get(self.url(tail)) if method == "get" else self.send(method, self.url(tail), data)
                    self.error(response, 404, "not_found")
                    self.assertEqual(self.o("pack/" + tail).status_code, 404)

    def test_start_and_mark_registered_are_as_before(self):
        load_cards(self.site, 1)
        reg = make_registration(self.site)
        with override_settings(ACTIVATION_CARDS_ENABLED=False):
            started = self.start(reg)
            self.assertEqual(started.status_code, 200, started.content)
            self.assertNotIn("activation_card", started.json())
            done = self.registered(reg)
            self.assertEqual(done.status_code, 200, done.content)
            self.assertNotIn("activation_card", done.json())
            detail = self.dash_get(f"pack/orders/{reg.pack_order.public_id}/").json()["registration"]
            self.assertNotIn("activation_card", detail)
            listed = self.dash_get("pack/registrations/?filter=all").json()["registrations"][0]
            self.assertNotIn("activation_card", listed)
        self.assertEqual(self.card(1).status, "free")

    def test_the_deploy_check(self):
        with override_settings(PAYMENT_CREDENTIALS_KEY="", PACK_ENABLED=True):
            self.assertEqual([e.id for e in check_activation_cards(None)], ["activation_cards.E001"])
        with override_settings(PACK_ENABLED=False):
            self.assertEqual([e.id for e in check_activation_cards(None)], ["activation_cards.E002"])
        with override_settings(ACTIVATION_CARDS_ENABLED=False, PAYMENT_CREDENTIALS_KEY=""):
            self.assertEqual(check_activation_cards(None), [])


class ErasureTests(CardCase):
    def used_and_held(self):
        load_cards(self.site, 3)
        done, open_ = make_registration(self.site), make_registration(self.site)
        self.start(done)
        self.start(open_)
        self.registered(done)
        return done, open_

    def test_the_pin_is_erased_90_days_after_use(self):
        self.used_and_held()
        rule = "activation_card_pins"
        early = timezone.now() + timedelta(days=89)
        late = timezone.now() + timedelta(days=91)
        with override_settings(DOB_ERASE_ENABLED=True):
            self.assertEqual(retention.run_all(now=early, only=[rule]).counts, {rule: 0})
            self.assertEqual(retention.run_all(now=late, dry_run=True, only=[rule]).counts, {rule: 1})
            self.assertTrue(self.card(1).pin_encrypted)
            self.assertEqual(retention.run_all(now=late, only=[rule]).counts, {rule: 1})
        self.assertEqual((self.card(1).pin_encrypted, self.card(1).id_number, self.card(1).status),
                         ("", "TEST-0001", "used"))
        self.assertTrue(self.card(2).pin_encrypted and self.card(3).pin_encrypted)

    def test_the_pin_rule_waits_for_its_switch(self):
        self.used_and_held()
        with override_settings(DOB_ERASE_ENABLED=False):
            report = retention.run_all(now=timezone.now() + timedelta(days=91), only=["activation_card_pins"])
        self.assertEqual(report.switched_off, ["activation_card_pins"])
        self.assertTrue(self.card(1).pin_encrypted)

    @override_settings(RETENTION_ENABLED=True)
    def test_account_disposal_erases_every_pin_of_its_sites(self):
        self.used_and_held()
        other = self.other_site()[1]
        load_cards(other, 1)
        counts = account_retention.dispose_account(self.account, now=timezone.now(), rule="test", dry_run=True)
        self.assertEqual(counts["activation_card_pins"], 3)
        self.assertTrue(self.card(2).pin_encrypted)
        account_retention.dispose_account(self.account, now=timezone.now(), rule="test")
        self.assertFalse(ActivationCard.objects.filter(site=self.site).exclude(pin_encrypted="").exists())
        self.assertTrue(ActivationCard.objects.get(site=other).pin_encrypted)

    def test_the_site_purge_deletes_its_cards(self):
        self.used_and_held()
        other = self.other_site()[1]
        load_cards(other, 1)
        with transaction.atomic():
            counts = purge._clear_details(self.site.pk, timezone.now())
        self.assertEqual(counts["activation_cards"], 3)
        self.assertFalse(ActivationCard.objects.filter(site=self.site).exists())
        self.assertFalse(ActivationCardEvent._base_manager.filter(site=self.site).exists())
        self.assertEqual(ActivationCard.objects.filter(site=other).count(), 1)

    def test_removing_one_test_member_keeps_the_cards(self):
        done, _ = self.used_and_held()
        with transaction.atomic():
            counts = purge._clear_details(self.site.pk, timezone.now(), member_id=done.member_id)
        self.assertNotIn("activation_cards", counts)
        self.assertEqual(ActivationCard.objects.filter(site=self.site).count(), 3)

    def test_the_export_has_no_pin_and_no_card(self):
        self.used_and_held()
        exported = str(pack_retention.export_packs(Site.objects.filter(pk=self.site.pk)))
        exported += str(account_retention.export_account_data(self.account, actor=None, request_ref="test"))
        self.assertNotIn("TESTPIN", exported)
        self.assertNotIn("pin_encrypted", exported)
        self.assertNotIn(self.card(1).pin_encrypted, exported)
        self.assertNotIn("TEST-0003", exported)

    def test_a_test_order_with_a_card_is_not_deleted(self):
        _, open_ = self.used_and_held()
        order = open_.pack_order
        args = ("pack_delete_test_order", "--site", self.site_id, "--order", order.order_number, "--apply")
        with override_settings(DEBUG=True, APP_ENVIRONMENT=""):
            with self.assertRaisesMessage(CommandError, "activation card"):
                call_command(*args, stdout=StringIO())
            self.assertTrue(PackOrder.objects.filter(pk=order.pk).exists())
            self.act(open_, "card/put-back/", {"card_id": self.card(2).public_id, "confirm": True})
            call_command(*args, stdout=StringIO())
        self.assertFalse(PackOrder.objects.filter(pk=order.pk).exists())
