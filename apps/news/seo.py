"""SEO / social-sharing helpers for news posts.

Resolves the fallback chains and builds JSON-LD from a NewsPost so the
templates stay free of logic.
"""
import json

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.templatetags.static import static
from django.utils.safestring import mark_safe

_JSON_ESCAPES = {ord(">"): "\\u003E", ord("<"): "\\u003C", ord("&"): "\\u0026"}


def absolute_url(url):
    """Make a site-relative URL absolute using settings.SITE_URL."""
    if not url or url.startswith(("http://", "https://")):
        return url or ""
    return settings.SITE_URL.rstrip("/") + "/" + url.lstrip("/")


def _json_for_script(data):
    """Serialize to JSON that is safe inside a <script> element."""
    return mark_safe(json.dumps(data, cls=DjangoJSONEncoder).translate(_JSON_ESCAPES))


def _file_url(field_file):
    return absolute_url(field_file.url) if field_file else ""


def _is_indexable_article(post):
    """Article JSON-LD only for published, indexable posts that are their own canonical."""
    if post.status != post.Status.PUBLISHED or post.robots == post.Robots.NOINDEX:
        return False
    own_url = absolute_url(post.get_absolute_url())
    return not post.canonical_url or post.canonical_url.rstrip("/") == own_url.rstrip("/")


def _prune(data):
    return {k: v for k, v in data.items() if v not in ("", None, [], {})}


def build_seo(post):
    """Return resolved SEO/social values for a post."""
    title = post.meta_title or post.title
    description = post.meta_description or post.summary
    canonical = post.canonical_url or absolute_url(post.get_absolute_url())
    image = _file_url(post.social_image) or _file_url(post.featured_image)
    image_alt = post.social_image_alt or post.featured_image_alt

    seo = {
        "title": title,
        "description": description,
        "canonical": canonical,
        "language": post.language,
        "social_title": post.social_title or title,
        "social_description": post.social_description or description,
        "social_image": image,
        "social_image_alt": image_alt,
        "x_handle": post.x_handle,
        "featured_image_url": _file_url(post.featured_image),
        "jsonld": (
            _json_for_script(_article_jsonld(post, title, description, canonical, image))
            if _is_indexable_article(post) else None
        ),
        "faq_jsonld": None,
    }

    faq_items = list(post.faq_items.all())
    if faq_items:
        seo["faq_jsonld"] = _json_for_script({
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [
                {
                    "@type": "Question",
                    "name": item.question,
                    "acceptedAnswer": {"@type": "Answer", "text": item.answer},
                }
                for item in faq_items
            ],
        })
    return seo


def _article_jsonld(post, title, description, canonical, image):
    modified = post.last_updated or post.updated_at
    return _prune({
        "@context": "https://schema.org",
        "@type": post.schema_type,
        "headline": title[:110],
        "description": description,
        "mainEntityOfPage": canonical,
        "url": canonical,
        "image": [image] if image else [],
        "datePublished": post.published_at.isoformat() if post.published_at else "",
        "dateModified": modified.isoformat(),
        "inLanguage": post.language,
        "wordCount": len(post.body.split()),
        "keywords": ", ".join(post.tag_list),
        "articleSection": [c.name for c in post.categories.all()],
        "about": _prune({"@type": "Thing", "name": post.main_topic}) if post.main_topic else None,
        "author": (
            {"@type": "Person", "name": post.author.get_username()}
            if post.author_id else None
        ),
        "publisher": {
            "@type": "Organization",
            "name": settings.PUBLISHER_NAME,
            "logo": {
                "@type": "ImageObject",
                "url": absolute_url(static(settings.PUBLISHER_LOGO_STATIC_PATH)),
            },
        },
        "isBasedOn": post.external_source_url,
        "citation": [
            {"@type": "CreativeWork", "name": s.source_name, "url": s.source_url}
            for s in post.sources.all()
        ],
    })
