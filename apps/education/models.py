"""Product education: blog-style articles a Santé store owner writes about a catalog product,
read by the members of that site. Site-scoped: every query filters by site. Write through
apps/education/services.py only (it validates the body blocks and handles the stored images)."""
from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.common.ids import new_public_id

DRAFT, PUBLISHED = "draft", "published"
STATUSES = [(DRAFT, "Draft"), (PUBLISHED, "Published")]


def new_article_id():
    return new_public_id("part")


class ProductArticle(models.Model):
    public_id = models.CharField(max_length=40, unique=True, default=new_article_id, editable=False)
    site = models.ForeignKey("sites.Site", on_delete=models.PROTECT, related_name="product_articles")
    product = models.ForeignKey("catalog.CatalogProduct", on_delete=models.PROTECT, related_name="articles")
    title = models.CharField(max_length=120)
    summary = models.CharField(max_length=200, blank=True, default="")
    cover_key = models.CharField(max_length=200, blank=True, default="")  # public media key
    body = models.JSONField(default=list, blank=True)  # blocks, checked in services.py
    status = models.CharField(max_length=10, choices=STATUSES, default=DRAFT)
    sort_order = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "created_at", "pk"]
        indexes = [models.Index(fields=["site", "status", "sort_order"], name="education_article_site_order")]
        constraints = [
            models.CheckConstraint(condition=models.Q(sort_order__gte=1), name="education_article_order_min"),
        ]

    def __str__(self):
        return self.public_id


# ---------------------------------------------------------------------------------------------
# Product Information Center (PIC): master content per Catalog, never per Site. Every row below
# carries the editorial workflow; the member API reads ONLY `published_data` (the snapshot that
# publish writes), never the editable columns. Write through apps/education/editorial.py.
# Rich text is never stored as HTML: long text is a list of blocks
# [{"type": "p"|"h"|"list", "text"?, "items"?}], everything else plain text.
# ---------------------------------------------------------------------------------------------
PIC_DRAFT, PIC_PENDING, PIC_APPROVED, PIC_PUBLISHED, PIC_ARCHIVED = (
    "draft", "pending_review", "approved", "published", "archived")
PIC_STATUSES = [(PIC_DRAFT, "Draft"), (PIC_PENDING, "Pending review"), (PIC_APPROVED, "Approved"),
                (PIC_PUBLISHED, "Published"), (PIC_ARCHIVED, "Archived")]
PIC_STUDY_TYPES = ["systematic_review", "meta_analysis", "randomized_controlled_trial", "human_clinical",
                   "observational", "animal", "laboratory", "narrative_review", "other"]
PIC_ICONS = ["leaf", "sparkle", "cup", "heart", "info", "shield", "drop", "kidney", "pulse", "gut",
             "microscope", "chat", "board", "image", "shield-check"]


def _staff_fk():
    return models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="+")


class EditorialRow(models.Model):
    """The workflow every PIC content row shares. A row is visible to members when
    `published_at` is set and the status is not archived; editing a published row moves it back
    to draft but its snapshot stays live until the next publish (or an archive)."""

    status = models.CharField(max_length=16, choices=PIC_STATUSES, default=PIC_DRAFT)
    is_sample = models.BooleanField(default=False)  # development sample, never real content
    published_data = models.JSONField(null=True, blank=True, default=None)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    created_by = _staff_fk()
    updated_by = _staff_fk()
    reviewed_by = _staff_fk()
    published_by = _staff_fk()

    class Meta:
        abstract = True


class ProductCategory(EditorialRow):
    """A listing category. `code` is the CatalogProduct.category value it stands for."""
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_categories")
    code = models.CharField(max_length=20)
    slug = models.SlugField(max_length=60)
    name = models.CharField(max_length=80)
    icon = models.CharField(max_length=20, blank=True, default="leaf")
    banner_key = models.CharField(max_length=200, blank=True, default="")
    description = models.CharField(max_length=300, blank=True, default="")
    tab = models.CharField(max_length=10, choices=[("sante", "Santé products"), ("partner", "Partner brands")],
                           default="sante")
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["catalog", "slug"], name="pic_category_slug_uniq"),
            models.UniqueConstraint(fields=["catalog", "code"], name="pic_category_code_uniq"),
        ]


class ProductFamily(EditorialRow):
    """The shared content of one formulation. `content` holds the repeatable and long sections
    (about, highlights, advantages, quick_facts, nutrition, dietary, full_list, usage, quality, health_intro,
    research_summary, nutrition_facts_image key) as ordered JSON; variants inherit them unless they override."""
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_families")
    category = models.ForeignKey(ProductCategory, on_delete=models.PROTECT, related_name="families")
    slug = models.SlugField(max_length=80)
    name = models.CharField(max_length=120)
    tagline = models.CharField(max_length=200, blank=True, default="")
    short_description = models.TextField(blank=True, default="")
    keywords = models.JSONField(default=list, blank=True)
    content = models.JSONField(default=dict, blank=True)
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [models.UniqueConstraint(fields=["catalog", "slug"], name="pic_family_slug_uniq")]


class ProductVariant(EditorialRow):
    """One packaging of a family, 1:1 with an existing CatalogProduct (its id, code, images and
    orders are untouched), or with none (info-only: `sku` and `image_key` stand in for the product). `overrides` = {"set": {key: value}, "hidden": [key]}: a key in "hidden"
    is intentionally hidden, a key absent from both is inherited from the family."""
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_variants")
    family = models.ForeignKey(ProductFamily, on_delete=models.PROTECT, related_name="variants")
    # null = an "info-only" variant (PIC-INFO-ONLY): not in the selling catalog, so no price, stock or order.
    product = models.OneToOneField("catalog.CatalogProduct", null=True, blank=True, on_delete=models.PROTECT,
                                   related_name="pic_variant")
    sku = models.CharField(max_length=64, blank=True, default="")  # the code of an info-only variant
    image_key = models.CharField(max_length=200, blank=True, default="")  # main photo of an info-only variant
    slug = models.SlugField(max_length=80)
    variant_label = models.CharField(max_length=120, blank=True, default="")
    packaging = models.CharField(max_length=80, blank=True, default="")
    overrides = models.JSONField(default=dict, blank=True)
    order_url = models.URLField(max_length=500, blank=True, default="")
    order = models.PositiveIntegerField(default=1)
    featured = models.BooleanField(default=False)
    is_new = models.BooleanField(default=False)
    sachets = models.PositiveSmallIntegerField(null=True, blank=True)  # packaging count (spec 19.2)
    servings = models.PositiveSmallIntegerField(null=True, blank=True)  # servings per pack (spec 19.2)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [models.UniqueConstraint(fields=["catalog", "slug"], name="pic_variant_slug_uniq")]


class ProductDisplayGroup(EditorialRow):
    """Several variants shown as ONE catalog card with option selectors (display only: each member
    keeps its own variant row, SKU and detail page). `option_groups` =
    [{"key", "label", "values": [{"key", "label"}]}], in display order. `default_variant` is the
    member a card opens first; SET_NULL because variants are never deleted and a missing default
    simply falls back to the first live member."""
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_display_groups")
    category = models.ForeignKey(ProductCategory, on_delete=models.PROTECT, related_name="display_groups")
    slug = models.SlugField(max_length=80)
    title = models.CharField(max_length=120)
    description = models.TextField(blank=True, default="")
    option_groups = models.JSONField(default=list, blank=True)
    default_variant = models.ForeignKey(ProductVariant, null=True, blank=True, on_delete=models.SET_NULL,
                                        related_name="+")
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [models.UniqueConstraint(fields=["catalog", "slug"], name="pic_display_group_slug_uniq")]


class ProductDisplayGroupItem(models.Model):
    """One member of a display group. A variant belongs to at most one group (one-to-one)."""
    group = models.ForeignKey(ProductDisplayGroup, on_delete=models.CASCADE, related_name="items")
    variant = models.OneToOneField(ProductVariant, on_delete=models.PROTECT, related_name="display_group_item")
    options = models.JSONField(default=dict, blank=True)  # {option group key: value key}
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]


class Ingredient(EditorialRow):
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_ingredients")
    slug = models.SlugField(max_length=80)
    name = models.CharField(max_length=120)
    image_key = models.CharField(max_length=200, blank=True, default="")
    short = models.CharField(max_length=300, blank=True, default="")
    detail_blocks = models.JSONField(default=list, blank=True)
    role = models.CharField(max_length=200, blank=True, default="")
    precautions = models.JSONField(default=list, blank=True)
    order = models.PositiveIntegerField(default=1)  # display order (spec 22)

    class Meta:
        ordering = ["order", "name", "pk"]
        constraints = [models.UniqueConstraint(fields=["catalog", "slug"], name="pic_ingredient_slug_uniq")]


class FamilyIngredient(models.Model):
    family = models.ForeignKey(ProductFamily, on_delete=models.CASCADE, related_name="ingredient_links")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="family_links")
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [models.UniqueConstraint(fields=["family", "ingredient"], name="pic_family_ingredient_uniq")]


class HealthTopic(EditorialRow):
    """General education about a topic. What a product may say about it lives on ProductTopic."""
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_topics")
    slug = models.SlugField(max_length=80)
    name = models.CharField(max_length=120)
    icon = models.CharField(max_length=20, blank=True, default="info")
    image_key = models.CharField(max_length=200, blank=True, default="")
    short_description = models.CharField(max_length=300, blank=True, default="")
    intro = models.TextField(blank=True, default="")
    why_it_matters = models.TextField(blank=True, default="")
    general_precautions = models.JSONField(default=list, blank=True)
    related_topics = models.JSONField(default=list, blank=True)  # slugs
    nutritional_concepts = models.JSONField(default=list, blank=True)  # [{name, note}] (spec 22)
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [models.UniqueConstraint(fields=["catalog", "slug"], name="pic_topic_slug_uniq")]


class ResearchPublication(EditorialRow):
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_publications")
    title = models.CharField(max_length=300)
    authors = models.CharField(max_length=300, blank=True, default="")
    year = models.PositiveSmallIntegerField(null=True, blank=True)  # derived from published_on when that is set
    published_on = models.DateField(null=True, blank=True)  # full publication date (spec 23)
    journal = models.CharField(max_length=200, blank=True, default="")
    doi = models.CharField(max_length=120, blank=True, default="")
    pubmed_id = models.CharField(max_length=20, blank=True, default="")
    url = models.URLField(max_length=500, blank=True, default="")
    document_key = models.CharField(max_length=200, blank=True, default="")
    study_type = models.CharField(max_length=30, blank=True, default="")
    scope = models.CharField(max_length=30, blank=True, default="general")
    subject = models.CharField(max_length=200, blank=True, default="")
    summary = models.TextField(blank=True, default="")
    findings = models.TextField(blank=True, default="")
    limitations = models.TextField(blank=True, default="")
    population = models.CharField(max_length=300, blank=True, default="")  # population / sample (spec 23)
    formulation_studied = models.CharField(max_length=200, blank=True, default="")  # ingredient/formulation studied
    order = models.PositiveIntegerField(default=1)  # display order; ties keep newest year first
    topics = models.ManyToManyField(HealthTopic, blank=True, related_name="publications")
    ingredients = models.ManyToManyField(Ingredient, blank=True, related_name="publications")

    class Meta:
        ordering = ["order", "-year", "pk"]


class ProductTopic(EditorialRow):
    """The reviewed, product-specific relation of a family to a health topic. A topic card
    appears on a product only when this row is published."""
    family = models.ForeignKey(ProductFamily, on_delete=models.CASCADE, related_name="topic_links")
    topic = models.ForeignKey(HealthTopic, on_delete=models.PROTECT, related_name="product_links")
    summary = models.CharField(max_length=300, blank=True, default="")
    nutrients = models.JSONField(default=list, blank=True)  # [{name, note}]
    research_says = models.JSONField(default=list, blank=True)  # [{text, scope}]
    evidence = models.JSONField(default=dict, blank=True)  # {types, limitations, establishes_product_benefit}
    practical = models.JSONField(default=list, blank=True)  # blocks
    talking_guide = models.JSONField(default=list, blank=True)  # [{q, a}] distributors only
    precautions = models.JSONField(default=list, blank=True)
    claims_to_avoid = models.JSONField(default=list, blank=True)  # distributors only
    publications = models.ManyToManyField(ResearchPublication, blank=True, related_name="topic_links")
    ingredients = models.ManyToManyField(Ingredient, blank=True, related_name="topic_links")
    featured = models.BooleanField(default=False)
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [models.UniqueConstraint(fields=["family", "topic"], name="pic_product_topic_uniq")]


class ProductResearchLink(EditorialRow):
    """A shared publication linked to a family, with the product-specific reading of it kept
    apart from the study summary (spec 23). An editorial row: a link is shown to members only
    when it is published (review before publish)."""
    family = models.ForeignKey(ProductFamily, on_delete=models.CASCADE, related_name="research_links")
    publication = models.ForeignKey(ResearchPublication, on_delete=models.PROTECT, related_name="product_links")
    order = models.PositiveIntegerField(default=1)
    interpretation = models.JSONField(default=list, blank=True)  # blocks: what it means for this product
    evidence_scope = models.CharField(max_length=30, blank=True, default="general")
    limitations = models.TextField(blank=True, default="")
    featured = models.BooleanField(default=False)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [models.UniqueConstraint(fields=["family", "publication"], name="pic_product_research_uniq")]


class ProductFaq(EditorialRow):
    family = models.ForeignKey(ProductFamily, on_delete=models.CASCADE, related_name="faqs")
    question = models.CharField(max_length=300)
    answer_blocks = models.JSONField(default=list, blank=True)
    category = models.CharField(max_length=30, blank=True, default="")
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]


class DistributorItem(EditorialRow):
    """Distributor-only education of a family. `data` by kind: qa {question, response,
    explanation, topic, source, internal_notes}; guide {title, blocks}; claims {approved,
    recommended, needs_context, avoid, disclaimers}. Internal notes are never published."""
    QA, GUIDE, CLAIMS = "qa", "guide", "claims"
    KINDS = [(QA, "Customer Q&A"), (GUIDE, "Presentation guide"), (CLAIMS, "Claims and guidelines")]
    family = models.ForeignKey(ProductFamily, on_delete=models.CASCADE, related_name="distributor_items")
    kind = models.CharField(max_length=8, choices=KINDS)
    data = models.JSONField(default=dict, blank=True)
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]


class MarketingResource(EditorialRow):
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_resources")
    families = models.ManyToManyField(ProductFamily, blank=True, related_name="resources")
    title = models.CharField(max_length=200)
    type = models.CharField(max_length=30, blank=True, default="")
    thumb_key = models.CharField(max_length=200, blank=True, default="")
    file_key = models.CharField(max_length=200, blank=True, default="")
    preview_key = models.CharField(max_length=200, blank=True, default="")
    description = models.CharField(max_length=300, blank=True, default="")
    size_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    copy_text = models.TextField(blank=True, default="")
    member_visible = models.BooleanField(default=False)  # also listed under the product's downloads
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]


class Certification(EditorialRow):
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_certifications")
    families = models.ManyToManyField(ProductFamily, blank=True, related_name="certifications")
    name = models.CharField(max_length=200)
    issuer = models.CharField(max_length=200, blank=True, default="")
    number = models.CharField(max_length=100, blank=True, default="")
    issued = models.DateField(null=True, blank=True)
    expires = models.DateField(null=True, blank=True)
    verify_url = models.URLField(max_length=500, blank=True, default="")
    logo_key = models.CharField(max_length=200, blank=True, default="")
    document_key = models.CharField(max_length=200, blank=True, default="")
    scope = models.CharField(max_length=10, default="product")  # product | facility | company
    order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["order", "pk"]


class PicMedia(models.Model):
    """A file or video the editor can pick (the media library of the PIC editor). Image fields
    elsewhere store `key`; the alt text comes from here unless a field overrides it. A restricted
    file lives in the private store (apps/common/private_files.py) and has no public URL."""
    IMAGE, DOCUMENT, VIDEO = "image", "document", "video"
    KINDS = [(IMAGE, "Image"), (DOCUMENT, "Document"), (VIDEO, "Video")]
    catalog = models.ForeignKey("catalog.Catalog", on_delete=models.PROTECT, related_name="pic_media")
    key = models.CharField(max_length=200)
    name = models.CharField(max_length=200)
    alt = models.CharField(max_length=300, blank=True, default="")
    kind = models.CharField(max_length=10, choices=KINDS)
    size = models.PositiveBigIntegerField(null=True, blank=True)
    restricted = models.BooleanField(default=False)
    url = models.URLField(max_length=500, blank=True, default="")  # a video row only
    created_by = _staff_fk()
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["catalog", "key"], name="pic_media_key_uniq")]
