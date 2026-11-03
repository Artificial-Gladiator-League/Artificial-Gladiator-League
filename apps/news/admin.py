from django.contrib import admin

from .models import NewsCategory, NewsFAQItem, NewsPost, NewsSource


class NewsFAQItemInline(admin.StackedInline):
    model = NewsFAQItem
    extra = 0


class NewsSourceInline(admin.TabularInline):
    model = NewsSource
    extra = 0


@admin.register(NewsCategory)
class NewsCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug")
    search_fields = ("name",)
    prepopulated_fields = {"slug": ("name",)}


@admin.register(NewsPost)
class NewsPostAdmin(admin.ModelAdmin):
    list_display = ("title", "author", "status", "is_pinned", "published_at")
    list_filter = ("status", "is_pinned", "categories", "robots")
    search_fields = ("title", "body", "tags")
    prepopulated_fields = {"slug": ("title",)}
    raw_id_fields = ("author",)
    date_hierarchy = "published_at"
    filter_horizontal = ("categories", "related_posts")
    readonly_fields = ("reading_time",)
    inlines = [NewsFAQItemInline, NewsSourceInline]
    fieldsets = (
        (None, {
            "fields": (
                "title", "slug", "author", "summary", "body", "tags",
                "status", "is_pinned", "published_at",
            ),
        }),
        ("Content", {
            "fields": (
                "key_takeaway", "featured_image", "featured_image_alt",
                "categories", "external_source_url",
            ),
        }),
        ("Publishing", {
            "fields": ("last_updated", "reading_time", "language", "related_posts"),
        }),
        ("SEO", {
            "fields": (
                "meta_title", "meta_description", "canonical_url",
                "robots", "schema_type", "main_topic",
            ),
        }),
        ("Sharing", {
            "fields": (
                "social_title", "social_description", "social_image",
                "social_image_alt", "x_handle",
            ),
        }),
    )

    @admin.display(description="Reading time (min)")
    def reading_time(self, obj):
        return obj.reading_time if obj and obj.pk else "—"

    def save_model(self, request, obj, form, change):
        if not obj.author_id:
            obj.author = request.user
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        form.instance.related_posts.remove(form.instance)
