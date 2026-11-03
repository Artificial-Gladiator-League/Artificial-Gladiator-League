import math
import re

from django.conf import settings
from django.core.validators import (
    FileExtensionValidator, MaxLengthValidator, RegexValidator,
)
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.text import Truncator, slugify

IMAGE_EXTENSIONS = ["jpg", "jpeg", "png", "webp"]
WORDS_PER_MINUTE = 200


def default_language():
    """Default post language: base code of settings.LANGUAGE_CODE (e.g. 'en-us' -> 'en')."""
    return settings.LANGUAGE_CODE.split("-")[0]


class NewsCategory(models.Model):
    name = models.CharField(max_length=80, unique=True)
    slug = models.SlugField(max_length=100, unique=True, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "news categories"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:100] or "category"
        super().save(*args, **kwargs)


class NewsPost(models.Model):
    """An admin-authored news/announcement post (Codeforces-style blog feed)."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"

    class Robots(models.TextChoices):
        INDEX = "index", "Index"
        NOINDEX = "noindex", "Noindex"

    class SchemaType(models.TextChoices):
        NEWS_ARTICLE = "NewsArticle", "NewsArticle"
        BLOG_POSTING = "BlogPosting", "BlogPosting"

    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="news_posts",
    )
    summary = models.TextField(
        blank=True,
        help_text="Short preview shown in the feed. Auto-generated from the body if left blank.",
    )
    body = models.TextField(
        help_text="Markdown supported: **bold**, *italic*, `code`, [links](url).",
    )
    tags = models.CharField(
        max_length=255,
        blank=True,
        help_text="Comma-separated tags, e.g. \"tournaments, changelog\".",
    )
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.DRAFT,
    )
    is_pinned = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Set automatically the first time this post is published.",
    )

    # ── Content ───────────────────────────────
    key_takeaway = models.TextField(
        blank=True,
        validators=[MaxLengthValidator(500)],
        help_text="Short, factual answer shown near the top of the article.",
    )
    featured_image = models.FileField(
        upload_to="news/%Y/%m/", blank=True,
        validators=[FileExtensionValidator(IMAGE_EXTENSIONS)],
    )
    featured_image_alt = models.CharField(max_length=200, blank=True)
    categories = models.ManyToManyField(
        NewsCategory, blank=True, related_name="posts",
    )
    external_source_url = models.URLField(max_length=500, blank=True)

    # ── Publishing ────────────────────────────
    last_updated = models.DateTimeField(null=True, blank=True)
    language = models.CharField(
        max_length=10, choices=settings.LANGUAGES, default=default_language,
    )
    related_posts = models.ManyToManyField("self", blank=True, symmetrical=False)

    # ── SEO ───────────────────────────────────
    meta_title = models.CharField(
        max_length=60, blank=True, help_text="Falls back to the title.",
    )
    meta_description = models.CharField(
        max_length=160, blank=True, help_text="Falls back to the summary.",
    )
    canonical_url = models.URLField(max_length=500, blank=True)
    robots = models.CharField(
        max_length=10, choices=Robots.choices, default=Robots.INDEX,
    )
    schema_type = models.CharField(
        max_length=20, choices=SchemaType.choices, default=SchemaType.NEWS_ARTICLE,
    )
    main_topic = models.CharField(max_length=120, blank=True)

    # ── Sharing ───────────────────────────────
    social_title = models.CharField(
        max_length=70, blank=True, help_text="Falls back to the meta title, then the title.",
    )
    social_description = models.CharField(
        max_length=200, blank=True, help_text="Falls back to the meta description, then the summary.",
    )
    social_image = models.FileField(
        upload_to="news/social/%Y/%m/", blank=True,
        validators=[FileExtensionValidator(IMAGE_EXTENSIONS)],
        help_text="Falls back to the featured image.",
    )
    social_image_alt = models.CharField(
        max_length=200, blank=True, help_text="Falls back to the featured image alt.",
    )
    x_handle = models.CharField(
        max_length=16, blank=True,
        validators=[RegexValidator(
            r"^\s*@?[A-Za-z0-9_]{1,15}\s*$",
            "Enter a valid X handle (letters, digits, underscore; up to 15 characters).",
        )],
        help_text="Without the leading @.",
    )

    class Meta:
        ordering = ["-is_pinned", "-published_at"]
        indexes = [
            models.Index(fields=["status", "is_pinned", "-published_at"]),
        ]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("news:detail", kwargs={"slug": self.slug})

    @property
    def tag_list(self):
        return [t.strip() for t in self.tags.split(",") if t.strip()]

    @property
    def reading_time(self):
        """Estimated reading time in minutes (minimum 1), ignoring Markdown syntax."""
        text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", self.body)
        text = re.sub(r"[#*`>]+", " ", text)
        return max(1, math.ceil(len(text.split()) / WORDS_PER_MINUTE))

    def save(self, *args, **kwargs):
        self.x_handle = self.x_handle.strip().lstrip("@").strip()

        if not self.slug:
            base_slug = slugify(self.title)[:190] or "post"
            slug = base_slug
            n = 2
            while NewsPost.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base_slug}-{n}"
                n += 1
            self.slug = slug

        if not self.summary and self.body:
            self.summary = Truncator(self.body).words(40, truncate=" …")

        if self.status == self.Status.PUBLISHED and self.published_at is None:
            self.published_at = timezone.now()

        super().save(*args, **kwargs)


class NewsFAQItem(models.Model):
    post = models.ForeignKey(
        NewsPost, on_delete=models.CASCADE, related_name="faq_items",
    )
    question = models.CharField(max_length=300)
    answer = models.TextField()
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "FAQ item"

    def __str__(self):
        return self.question


class NewsSource(models.Model):
    post = models.ForeignKey(
        NewsPost, on_delete=models.CASCADE, related_name="sources",
    )
    source_name = models.CharField(max_length=200)
    source_url = models.URLField(max_length=500)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.source_name
