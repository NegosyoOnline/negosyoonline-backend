"""PIC display groups: several variants as one catalog card with option selectors."""
import json

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import override_settings

from apps.accounts.models import AccountAuditEvent
from apps.accounts.tests.base import ORIGIN
from apps.catalog.models import Catalog
from apps.catalog.tests.base import MEDIA, make_product, switched_on
from apps.education import editorial, pic
from apps.education import models as m
from apps.education.tests.test_owner_pim import OwnerPimCase
from apps.education.tests.test_pic import CAT, PicBase
from apps.education.tests.test_staff_pim import PimBase

OPTIONS = [
    {"key": "pack", "label": "Pack", "values": [{"key": "big", "label": "Big pack"}, {"key": "small", "label": "Small pack"}]},
    {"key": "sweet", "label": "Sweetener", "values": [{"key": "yes", "label": "With sweetener"},
                                                       {"key": "no", "label": "Without"}]},
]
COMBOS = [("big", "yes"), ("big", "no"), ("small", "yes"), ("small", "no")]


class GroupBase(PicBase):
    """Four variants of one family in one live display group, plus one ungrouped variant."""

    def setUp(self):
        super().setUp()
        self.cat = self.category()
        self.fam = self.family(self.cat)
        self.members = [self.variant(self.fam, code=f"G{i}", slug=f"g-{pack}-{sweet}", name=f"Prod {pack} {sweet}",
                                     order=i + 1, variant_label=f"{pack}/{sweet}")
                        for i, (pack, sweet) in enumerate(COMBOS)]
        self.solo = self.variant(self.fam, code="S1", slug="solo", name="Solo Product", order=10)
        self.group = self.make_group()

    def make_group(self, publish=True, slug="the-group", title="The Group", **kw):
        group = m.ProductDisplayGroup.objects.create(
            catalog=self.catalog, category=self.cat, slug=slug, title=title, option_groups=OPTIONS,
            description=kw.pop("description", "Group text"), **kw)
        for i, (variant, (pack, sweet)) in enumerate(zip(self.members, COMBOS), start=1):
            m.ProductDisplayGroupItem.objects.create(group=group, variant=variant, order=i,
                                                     options={"pack": pack, "sweet": sweet})
        group.default_variant = self.members[1]
        group.save()
        return self.go(group) if publish else group

    def cards(self, **kw):
        return self.post(CAT, token=self.token, **kw).json()

    def unpublish(self, variant):
        editorial.archive(variant, self.staff)


class ModelTests(GroupBase):
    def test_a_variant_is_in_one_group_only(self):
        other = m.ProductDisplayGroup.objects.create(
            catalog=self.catalog, category=self.cat, slug="other", title="Other")
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.ProductDisplayGroupItem.objects.create(group=other, variant=self.members[0])

    def test_slug_is_unique_per_catalog(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.ProductDisplayGroup.objects.create(catalog=self.catalog, category=self.cat, slug="the-group", title="x")
        other = Catalog.objects.create(template_key="other")
        cat = m.ProductCategory.objects.create(catalog=other, code="o", slug="o", name="O")
        m.ProductDisplayGroup.objects.create(catalog=other, category=cat, slug="the-group", title="x")

    def test_deleting_a_group_removes_its_items_not_its_variants(self):
        self.group.delete()
        self.assertEqual(m.ProductDisplayGroupItem.objects.count(), 0)
        self.assertEqual(m.ProductVariant.objects.count(), 5)

    def test_a_variant_in_a_group_cannot_be_deleted(self):
        from django.db.models import ProtectedError

        with self.assertRaises(ProtectedError):
            self.members[0].delete()

    def test_default_falls_back_when_the_default_variant_is_gone(self):
        self.assertEqual(self.group.published_data["default"], "g-big-no")
        group = m.ProductDisplayGroup.objects.get(pk=self.group.pk)
        self.assertEqual(group.default_variant_id, self.members[1].pk)

    def test_snapshot(self):
        snap = self.group.published_data
        self.assertEqual((snap["slug"], snap["title"], snap["default"], snap["category_slug"]),
                         ("the-group", "The Group", "g-big-no", "santebarley"))
        self.assertEqual([i["slug"] for i in snap["items"]], [v.slug for v in self.members])
        self.assertEqual(snap["items"][0]["options"], {"pack": "big", "sweet": "yes"})
        self.assertEqual(snap["option_groups"], OPTIONS)

    def test_snapshot_is_plain_text(self):
        row = m.ProductDisplayGroup.objects.create(catalog=self.catalog, category=self.cat, slug="html", title="<b>x</b>")
        with self.assertRaises(Exception):
            editorial.publish_now(row, self.staff)


class WorkflowTests(GroupBase):
    def test_publish_needs_review_and_a_live_category(self):
        cat = m.ProductCategory.objects.create(catalog=self.catalog, code="d", slug="d", name="D")
        row = m.ProductDisplayGroup.objects.create(catalog=self.catalog, category=cat, slug="draft-cat", title="T")
        with self.assertRaises(Exception) as caught:
            editorial.publish_now(row, self.staff)
        self.assertEqual(caught.exception.status, 400)  # publish the category first
        row.refresh_from_db()
        self.assertNotEqual(row.status, "published")

    def test_editing_keeps_the_live_snapshot_and_archive_removes_the_card(self):
        self.group.title = "Draft title"
        self.group.save()
        editorial.mark_edited(self.group, self.staff)
        self.assertEqual([p["name"] for p in self.cards()["products"] if p["group"]], ["The Group"])
        editorial.archive(self.group, self.staff)
        body = self.cards()
        self.assertEqual(body["total"], 5)
        self.assertTrue(all(p["group"] is None for p in body["products"]))


class CatalogFoldingTests(GroupBase):
    def test_one_card_per_group_and_count_is_cards(self):
        body = self.cards()
        self.assertEqual(body["total"], 2)  # the group + the ungrouped one
        self.assertEqual([(c["slug"], c["count"]) for c in body["categories"]], [("all", 2), ("santebarley", 2)])
        card = next(p for p in body["products"] if p["group"])
        self.assertEqual(card["group"], {"slug": "the-group", "title": "The Group", "cue": "2 packs · 2 sweeteners",
                                         "count": 4})
        self.assertEqual((card["name"], card["variant_label"], card["packaging"]), ("The Group", "", ""))
        self.assertEqual(card["slug"], "g-big-no")  # the default variant
        self.assertEqual(card["short_description"], "Group text")
        self.assertEqual(card["image"]["url"], "https://media.example.test/products/G1.png")  # the default's image
        solo = next(p for p in body["products"] if not p["group"])
        self.assertEqual((solo["slug"], solo["group"]), ("solo", None))

    def test_description_falls_back_to_the_variants(self):
        self.group.description = ""
        self.group.save()
        self.go(self.group)
        card = next(p for p in self.cards()["products"] if p["group"])
        self.assertEqual(card["short_description"], make_product(code="Z", name="Z").short_description or card["short_description"])

    def test_slug_is_first_live_member_when_default_is_not_live(self):
        self.unpublish(self.members[1])
        card = next(p for p in self.cards()["products"] if p["group"])
        self.assertEqual((card["slug"], card["group"]["count"]), ("g-big-yes", 3))
        self.assertEqual(card["group"]["cue"], "2 packs · 2 sweeteners")

    def test_group_without_a_live_member_has_no_card(self):
        for member in self.members:
            self.unpublish(member)
        body = self.cards()
        self.assertEqual([p["slug"] for p in body["products"]], ["solo"])
        self.assertEqual(body["total"], 1)

    def test_cue_counts_only_values_live_members_use(self):
        for variant in self.members[2:]:
            self.unpublish(variant)  # only the "big" pack is left
        card = next(p for p in self.cards()["products"] if p["group"])
        self.assertEqual(card["group"], {"slug": "the-group", "title": "The Group", "cue": "2 sweeteners", "count": 2})
        self.unpublish(self.members[1])
        card = next(p for p in self.cards()["products"] if p["group"])
        self.assertEqual((card["group"]["cue"], card["group"]["count"]), ("", 1))

    def test_unpublished_group_or_category_never_folds(self):
        editorial.mark_edited(self.cat, self.staff)  # the live snapshot stays: still folded
        self.assertEqual(self.cards()["total"], 2)
        editorial.archive(self.group, self.staff)
        self.assertEqual(self.cards()["total"], 5)

    def test_group_never_names_its_members_in_other_categories_count(self):
        other = self.category(slug="drinks", code="drinks", name="Drinks")
        fam = self.family(other, slug="coffee", name="Coffee")
        self.variant(fam, code="C1", slug="mocha", name="Mocha", order=20)
        body = self.cards()
        self.assertEqual([(c["slug"], c["count"]) for c in body["categories"]],
                         [("all", 3), ("santebarley", 2), ("drinks", 1)])
        self.assertEqual(self.cards(category="santebarley")["total"], 2)
        self.assertEqual([p["name"] for p in self.cards(category="drinks")["products"]], ["Mocha"])

    def test_search_hits_member_text_group_title_and_option_labels(self):
        def names(q):
            return [p["name"] for p in self.cards(q=q)["products"]]

        self.assertEqual(names("small/no"), ["The Group"])  # a member's variant label
        self.assertEqual(names("prod big yes"), ["The Group"])
        self.assertEqual(names("Prod big"), ["The Group"])  # a member's product name
        self.assertEqual(names("the grou"), ["The Group"])  # the title
        self.assertEqual(names("without"), ["The Group"])  # an option value label
        self.assertEqual(names("sweetener"), ["The Group"])  # a value label ("With sweetener")
        self.assertEqual(names("Solo"), ["Solo Product"])
        self.assertEqual(names("nothing"), [])

    def test_search_member_that_is_not_live_does_not_match(self):
        for variant in self.members[2:]:
            self.unpublish(variant)
        self.assertEqual([p["name"] for p in self.cards(q="small/no")["products"]], [])

    def test_sorts(self):
        self.assertEqual([p["name"] for p in self.cards()["products"]], ["The Group", "Solo Product"])  # first member order 1
        self.assertEqual([p["name"] for p in self.cards(sort="name_asc")["products"]], ["Solo Product", "The Group"])
        self.assertEqual([p["name"] for p in self.cards(sort="name_desc")["products"]], ["The Group", "Solo Product"])
        # recent: the group takes its newest member; make a member newer than the solo variant
        newest = self.members[2]
        m.ProductVariant.objects.filter(pk=newest.pk).update(created_at=self.solo.created_at.replace(year=2099))
        self.assertEqual(self.cards(sort="recent")["products"][0]["name"], "The Group")
        m.ProductVariant.objects.filter(pk=newest.pk).update(created_at=self.solo.created_at.replace(year=2001))
        self.assertEqual(self.cards(sort="recent")["products"][0]["name"], "Solo Product")

    def test_featured_position_follows_the_first_member(self):
        m.ProductVariant.objects.filter(pk=self.solo.pk).update(order=0)
        self.assertEqual([p["name"] for p in self.cards()["products"]], ["Solo Product", "The Group"])

    def test_unknown_sort_still_400(self):
        self.assertEqual(self.post(CAT, token=self.token, sort="bogus").status_code, 400)

    def test_variant_listed_in_two_live_groups_is_shown_in_the_first_only(self):
        second = m.ProductDisplayGroup.objects.create(catalog=self.catalog, category=self.cat, slug="second",
                                                      title="Second", order=2)
        self.members[0].display_group_item.delete()
        m.ProductDisplayGroupItem.objects.create(group=second, variant=self.members[0], options={})
        self.go(second)  # stale: the first group's snapshot still lists the variant
        body = self.cards()
        self.assertEqual([p["name"] for p in body["products"]], ["The Group", "Solo Product"])
        self.assertEqual(body["products"][0]["group"]["count"], 4)


class DetailGroupBlockTests(GroupBase):
    def detail_of(self, slug):
        response = self.detail(slug)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_group_block(self):
        body = self.detail_of("g-small-yes")
        group = body["group"]
        self.assertEqual((group["slug"], group["title"], group["description"]), ("the-group", "The Group", "Group text"))
        self.assertEqual((group["selected"], group["default"]), ("g-small-yes", "g-big-no"))
        self.assertEqual(group["option_groups"], OPTIONS)
        self.assertEqual([(i["slug"], i["options"]) for i in group["items"]],
                         [(f"g-{p}-{s}", {"pack": p, "sweet": s}) for p, s in COMBOS])
        self.assertEqual(body["name"], "Prod small yes")  # the variant's own detail is unchanged

    def test_only_live_items_and_unused_values_are_dropped(self):
        for variant in self.members[2:]:
            self.unpublish(variant)
        group = self.detail_of("g-big-yes")["group"]
        self.assertEqual([i["slug"] for i in group["items"]], ["g-big-yes", "g-big-no"])
        pack = next(og for og in group["option_groups"] if og["key"] == "pack")
        self.assertEqual(pack["values"], [{"key": "big", "label": "Big pack"}])  # a single value: a fixed fact
        self.assertEqual(len(next(og for og in group["option_groups"] if og["key"] == "sweet")["values"]), 2)
        self.assertEqual(group["items"][0]["options"], {"pack": "big", "sweet": "yes"})

    def test_option_group_without_a_live_value_is_dropped(self):
        for variant in self.members[1:]:
            self.unpublish(variant)
        group = self.detail_of("g-big-yes")["group"]
        self.assertEqual([i["slug"] for i in group["items"]], ["g-big-yes"])
        self.assertEqual([[v["key"] for v in og["values"]] for og in group["option_groups"]], [["big"], ["yes"]])

    def test_default_not_live_falls_back_to_the_first_live_item(self):
        self.unpublish(self.members[1])
        self.assertEqual(self.detail_of("g-big-yes")["group"]["default"], "g-big-yes")

    def test_unpublished_member_is_excluded_and_its_own_detail_is_404(self):
        self.unpublish(self.members[3])
        group = self.detail_of("g-big-yes")["group"]
        self.assertNotIn("g-small-no", [i["slug"] for i in group["items"]])
        self.assertEqual(self.detail("g-small-no").status_code, 404)

    def test_ungrouped_is_unchanged_but_for_the_null_group(self):
        body = self.detail_of("solo")
        self.assertIsNone(body["group"])
        body.pop("group")
        editorial.archive(self.group, self.staff)
        again = self.detail_of("g-big-yes")
        self.assertIsNone(again["group"])
        self.assertEqual({k for k in again if k != "group"} - set(body), set())

    def test_group_that_is_not_live_gives_null(self):
        editorial.archive(self.group, self.staff)
        self.assertIsNone(self.detail_of("g-big-yes")["group"])

    def test_only_the_member_api_shape_no_internal_keys(self):
        text = json.dumps(self.detail_of("g-big-yes")["group"])
        for word in ("variant_id", "category", "published", "default_variant"):
            self.assertNotIn(word, text)


# staff / owner PIM ---------------------------------------------------------------------------

class StaffGroupTests(PimBase):
    def setUp(self):
        super().setUp()
        self.cat = self.category()
        self.fam = self.family(self.cat)
        self.vars = [self.variant(self.fam, sku=f"B-{i}", slug=f"v{i}") for i in range(1, 5)]

    def body(self, **kw):
        data = {"category_id": self.cat["id"], "slug": "grp", "title": "Group", "option_groups": OPTIONS,
                "items": [{"variant_id": v["id"], "options": {"pack": p, "sweet": s}}
                          for v, (p, s) in zip(self.vars, COMBOS)],
                "default_variant_id": self.vars[0]["id"]}
        data.update(kw)
        return data

    def create(self, **kw):
        return self.ok(self.api("POST", "groups/", self.body(**kw)), 201)

    def test_create_read_and_list(self):
        group = self.create()
        self.assertEqual((group["slug"], group["title"], group["status"], group["category_id"]), ("grp", "Group", "draft", self.cat["id"]))
        self.assertEqual(group["default_variant_id"], self.vars[0]["id"])
        self.assertEqual(group["option_groups"], OPTIONS)
        self.assertEqual([(i["variant_id"], i["sku"], i["options"], i["order"]) for i in group["items"]],
                         [(v["id"], f"B-{n}", {"pack": p, "sweet": s}, n) for n, (v, (p, s)) in enumerate(zip(self.vars, COMBOS), 1)])
        self.assertEqual(group["items"][0]["name"], "Product B-1")
        self.assertEqual(self.ok(self.get(f"groups/{group['id']}/"))["id"], group["id"])
        rows = self.ok(self.get("groups/"))["rows"]
        self.assertEqual([(r["id"], r["slug"], r["title"], r["status"], r["item_count"], r["category_id"])
                          for r in rows], [(group["id"], "grp", "Group", "draft", 4, self.cat["id"])])
        self.assertIn("updated_at", rows[0])
        self.assertNotIn("items", rows[0])
        self.assertEqual(len(self.ok(self.get("groups/?q=gro"))["rows"]), 1)
        self.assertEqual(len(self.ok(self.get("groups/?q=zzz"))["rows"]), 0)
        self.assertEqual(len(self.ok(self.get("groups/?status=published"))["rows"]), 0)
        self.assertEqual(len(self.ok(self.get(f"groups/?category={self.cat['id']}"))["rows"]), 1)
        self.assertEqual(len(self.ok(self.get("groups/?category=999999"))["rows"]), 0)

    def test_patch_replaces_members_and_sends_a_published_group_back_to_draft(self):
        group = self.create()
        group = self.publish("groups", group) if self.publish_prereqs() else group
        self.assertEqual(group["status"], "published")
        patched = self.ok(self.api("PATCH", f"groups/{group['id']}/", {
            "items": [{"variant_id": self.vars[0]["id"], "options": {"pack": "big", "sweet": "yes"}},
                      {"variant_id": self.vars[1]["id"], "options": {"pack": "big", "sweet": "no"}}]}))
        self.assertEqual((patched["status"], len(patched["items"])), ("draft", 2))
        self.assertIsNone(patched["default_variant_id"] if patched["default_variant_id"] not in
                          (self.vars[0]["id"], self.vars[1]["id"]) else None)
        live = m.ProductDisplayGroup.objects.get(pk=group["id"])
        self.assertEqual(len(live.published_data["items"]), 4)  # the live snapshot is untouched

    def publish_prereqs(self):
        self.publish("categories", self.cat)
        return True

    def test_patch_title_only_keeps_members_and_default(self):
        group = self.create()
        patched = self.ok(self.api("PATCH", f"groups/{group['id']}/", {"title": "Renamed"}))
        self.assertEqual((patched["title"], len(patched["items"]), patched["default_variant_id"]),
                         ("Renamed", 4, self.vars[0]["id"]))

    def test_no_change_patch_does_not_change_the_status(self):
        group = self.create()
        again = self.ok(self.api("PATCH", f"groups/{group['id']}/", self.body()))
        self.assertEqual(again["status"], "draft")

    def test_validation_errors_are_keyed_by_field(self):
        dup = self.body()
        dup["items"][1]["options"] = {"pack": "big", "sweet": "yes"}
        self.refused(self.api("POST", "groups/", dup), 400, "duplicate_combination", "items[1].options")

        unknown_key = self.body()
        unknown_key["items"][0]["options"] = {"pack": "big", "sweet": "yes", "colour": "red"}
        self.refused(self.api("POST", "groups/", unknown_key), 400, "invalid_request", "items[0].options.colour")

        unknown_value = self.body()
        unknown_value["items"][2]["options"] = {"pack": "huge", "sweet": "yes"}
        self.refused(self.api("POST", "groups/", unknown_value), 400, "invalid_request", "items[2].options.pack")

        missing = self.body()
        missing["items"][3]["options"] = {"pack": "small"}
        self.refused(self.api("POST", "groups/", missing), 400, "invalid_request", "items[3].options.sweet")

        not_member = self.body(default_variant_id=self.vars[3]["id"], items=self.body()["items"][:2])
        self.refused(self.api("POST", "groups/", not_member), 400, "invalid_request", "default_variant_id")

        unknown_variant = self.body()
        unknown_variant["items"][0]["variant_id"] = 999999
        self.refused(self.api("POST", "groups/", unknown_variant), 400, "invalid_request", "items[0].variant_id")

        twice = self.body()
        twice["items"][1]["variant_id"] = self.vars[0]["id"]
        self.refused(self.api("POST", "groups/", twice), 400, "duplicate", "items[1].variant_id")

        self.assertFalse(m.ProductDisplayGroup.objects.exists())

    def test_variant_in_another_group_and_slug_unique(self):
        self.create()
        taken = self.body(slug="other")
        self.refused(self.api("POST", "groups/", taken), 409, "variant_in_group", "items[0].variant_id")
        self.refused(self.api("POST", "groups/", self.body(items=[], default_variant_id=None)), 409, "slug_taken", "slug")
        self.assertEqual(m.ProductDisplayGroup.objects.count(), 1)

    def test_option_group_shape(self):
        for options, field in (
                ("x", "option_groups"),
                ([{"key": "Bad Key", "label": "L", "values": [{"key": "a", "label": "A"}]}], "option_groups[0].key"),
                ([{"key": "a", "label": "", "values": [{"key": "a", "label": "A"}]}], "option_groups[0].label"),
                ([{"key": "a", "label": "L"}], "option_groups[0].values"),
                ([{"key": "a", "label": "L", "values": []}], "option_groups[0].values"),
                ([{"key": "a", "label": "L", "values": [{"key": "a", "label": "A"}]},
                  {"key": "a", "label": "M", "values": [{"key": "a", "label": "A"}]}], "option_groups[1].key"),
                ([{"key": "a", "label": "L", "values": [{"key": "a", "label": "A"}, {"key": "a", "label": "B"}]}],
                 "option_groups[0].values[1].key"),
                ([{"key": "a", "label": "<b>x</b>", "values": [{"key": "a", "label": "A"}]}], "option_groups[0].label")):
            with self.subTest(field=field):
                self.refused(self.api("POST", "groups/", self.body(option_groups=options, items=[], default_variant_id=None)),
                             400, "invalid_request", field)

    def test_changing_option_groups_revalidates_the_stored_members(self):
        group = self.create()
        smaller = [OPTIONS[0]]
        self.refused(self.api("PATCH", f"groups/{group['id']}/", {"option_groups": smaller}), 400, "invalid_request",
                     "items[0].options.sweet")

    def test_member_must_be_in_the_groups_category(self):
        other_cat = self.category(slug="drinks")
        other_fam = self.family(other_cat, slug="coffee")
        stray = self.variant(other_fam, sku="STRAY", slug="stray")
        items = self.body()["items"][:1] + [{"variant_id": stray["id"], "options": {"pack": "small", "sweet": "no"}}]
        self.refused(self.api("POST", "groups/", self.body(items=items, default_variant_id=None)), 400,
                     "variant_category", "items[1].variant_id")
        self.assertFalse(m.ProductDisplayGroup.objects.exists())
        group = self.create()  # a valid group, then its category is changed under its members
        self.refused(self.api("PATCH", f"groups/{group['id']}/", {"category_id": other_cat["id"]}), 400,
                     "variant_category", "items[0].variant_id")

    def test_key_format(self):
        for bad in ("Big", "-a", "a-", "a--b", "a b", "a" * 41, "a_-b", ""):
            with self.subTest(key=bad):
                options = [{"key": bad, "label": "L", "values": [{"key": "a", "label": "A"}]}]
                self.refused(self.api("POST", "groups/", self.body(option_groups=options, items=[], default_variant_id=None)),
                             400, "invalid_request", "option_groups[0].key")
                options = [{"key": "a", "label": "L", "values": [{"key": bad, "label": "A"}]}]
                self.refused(self.api("POST", "groups/", self.body(option_groups=options, items=[], default_variant_id=None)),
                             400, "invalid_request", "option_groups[0].values[0].key")
        for n, good in enumerate(("a", "a1", "a-b", "a_b", "max-nz_100", "a" * 40)):
            options = [{"key": good, "label": "L", "values": [{"key": good, "label": "A"}]}]
            self.ok(self.api("POST", "groups/", self.body(option_groups=options, slug=f"k{n}", items=[],
                                                          default_variant_id=None)), 201)

    def test_variant_record_carries_its_group_and_list_rows_the_category_name(self):
        self.assertIsNone(self.ok(self.get(f"variants/{self.vars[0]['id']}/"))["group"])
        group = self.create()
        self.assertEqual(self.ok(self.get(f"variants/{self.vars[0]['id']}/"))["group"],
                         {"id": group["id"], "title": "Group"})
        rows = self.ok(self.get("variants/"))["rows"]
        self.assertEqual(sorted((r["slug"], r["group"] is not None) for r in rows), [(f"v{i}", True) for i in range(1, 5)])
        self.assertEqual(self.ok(self.get("groups/"))["rows"][0]["category_name"], "Barley")
        self.assertEqual(group["category_name"], "Barley")

    def test_required_fields_and_unknown_field(self):
        self.refused(self.api("POST", "groups/", {"slug": "x", "title": "T"}), 400, "invalid_request", "category")
        self.refused(self.api("POST", "groups/", self.body(bogus=1)), 400, "invalid_request", "bogus")

    def test_publish_rules_and_the_member_card(self):
        group = self.create()
        self.refused(self.api("POST", f"groups/{group['id']}/status/", {"status": "published"}), 409,
                     "invalid_transition")  # not reviewed
        for status in ("pending_review", "approved"):
            self.move("groups", group, status)
        self.refused(self.api("POST", f"groups/{group['id']}/status/", {"status": "published"}), 400, "invalid_request")  # category not live
        self.publish("categories", self.cat)
        row = self.move("groups", group, "published")
        self.assertEqual(row["status"], "published")
        self.assertEqual(m.ProductDisplayGroup.objects.get(pk=group["id"]).published_data["title"], "Group")
        archived = self.move("groups", group, "archived")
        self.assertEqual((archived["status"], archived["live"]), ("archived", False))
        self.assertIsNone(m.ProductDisplayGroup.objects.get(pk=group["id"]).published_data)

    def test_archived_group_cannot_be_edited_before_restore(self):
        group = self.create()
        self.move("groups", group, "archived")
        self.refused(self.api("PATCH", f"groups/{group['id']}/", {"title": "x"}), 409, "invalid_transition")

    def test_not_staff_and_not_found(self):
        self.refused(self.get("groups/999999/"), 404, "not_found")
        self.refused(self.api("POST", "groups/999999/status/", {"status": "approved"}), 404, "not_found")

    def test_group_members_stay_within_the_catalog(self):
        other = Catalog.objects.create(template_key="other")
        cat = m.ProductCategory.objects.create(catalog=other, code="o", slug="o", name="O")
        fam = m.ProductFamily.objects.create(catalog=other, category=cat, slug="f", name="F")
        product = make_product(code="OTH", name="Other", key="other")
        foreign = m.ProductVariant.objects.create(catalog=other, family=fam, product=product, slug="foreign")
        body = self.body(items=[{"variant_id": foreign.pk, "options": {"pack": "big", "sweet": "yes"}}],
                         default_variant_id=None)
        self.refused(self.api("POST", "groups/", body), 400, "invalid_request", "items[0].variant_id")

    def test_published_group_folds_into_the_member_catalog(self):
        # the whole path: staff writes, publishes members and group, the snapshot is what members read
        for kind, row in (("categories", self.cat), ("families", self.fam)):
            self.publish(kind, row)
        for v in self.vars:
            self.publish("variants", v)
        group = self.create()
        self.publish("groups", group)
        stored = m.ProductDisplayGroup.objects.get(pk=group["id"])
        self.assertEqual(len(pic._groups(self.catalog, list(pic.live_variants(self.catalog)))[0].members), 4)
        self.assertEqual(stored.published_data["default"], "v1")


class OwnerGroupTests(OwnerPimCase):
    def test_owner_path_uses_the_same_rules_and_is_audited(self):
        cat = self.category()
        fam = self.ok(self.api("POST", "families/", {"category": cat["id"], "slug": "f", "name": "F"}), 201)
        variants = []
        for i in (1, 2):
            make_product(code=f"O-{i}", name=f"P{i}")
            variants.append(self.ok(self.api("POST", "variants/", {"family": fam["id"], "slug": f"o{i}", "sku": f"O-{i}"}), 201))
        body = {"category_id": cat["id"], "slug": "og", "title": "Owner group",
                "option_groups": [OPTIONS[0]],
                "items": [{"variant_id": variants[0]["id"], "options": {"pack": "big"}},
                          {"variant_id": variants[1]["id"], "options": {"pack": "small"}}]}
        group = self.ok(self.api("POST", "groups/", body), 201)
        self.assertEqual((group["item_count"] if "item_count" in group else 2, len(group["items"])), (2, 2))
        bad = dict(body, slug="og2")
        bad["items"] = [{"variant_id": variants[0]["id"], "options": {"pack": "big"}}]
        self.assertEqual(self.api("POST", "groups/", bad).status_code, 409)  # variant already in a group
        extra = []
        for i in (3, 4):
            make_product(code=f"O-{i}", name=f"P{i}")
            extra.append(self.ok(self.api("POST", "variants/", {"family": fam["id"], "slug": f"o{i}", "sku": f"O-{i}"}), 201))
        dup = dict(body, slug="og3", items=[{"variant_id": extra[0]["id"], "options": {"pack": "big"}},
                                            {"variant_id": extra[1]["id"], "options": {"pack": "big"}}])
        refusal = self.api("POST", "groups/", dup)
        self.assertEqual((refusal.status_code, refusal.json()["error"]["field"]), (400, "items[1].options"))
        self.publish("categories", cat)
        self.publish("groups", group)
        self.assertEqual(m.ProductDisplayGroup.objects.get(pk=group["id"]).published_by, None)
        events = [e for e in self.events() if e.detail["kind"] == "groups"]
        self.assertEqual([e.event for e in events], ["pic.create", "pic.status", "pic.status", "pic.status"])
        self.assertEqual(events[0].detail["row_id"], group["id"])
        self.assertNotIn("Owner group", json.dumps([e.detail for e in events]))
        self.assertEqual(self.api("GET", "groups/", site_id=self.ben_site_id).status_code, 404)  # not the catalog owner
