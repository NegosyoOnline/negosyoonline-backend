"""Product education: blog-style articles a Santé store owner writes about a catalog product,
read by the members of that site. Site-scoped: every query filters by site. Write through
apps/education/services.py only (it validates the body blocks and handles the stored images)."""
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
