from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import NewsPost

User = get_user_model()


def _user(username, is_staff=False):
    return User.objects.create_user(
        username=username, email=f"{username}@e.com", password="x", is_staff=is_staff,
    )


def _post(title="Hello World", status=NewsPost.Status.PUBLISHED, **kw):
    defaults = dict(title=title, body="Body text here.", status=status)
    defaults.update(kw)
    return NewsPost.objects.create(**defaults)


class AccessControlTests(TestCase):
    def setUp(self):
        self.staff = _user("staffer", is_staff=True)
        self.regular = _user("regular")

    def test_anonymous_cannot_create(self):
        resp = self.client.get(reverse("news:create"))
        self.assertEqual(resp.status_code, 302)  # redirected to login

    def test_non_staff_cannot_create(self):
        self.client.force_login(self.regular)
        resp = self.client.get(reverse("news:create"))
        self.assertEqual(resp.status_code, 403)

    def test_non_staff_cannot_edit(self):
        post = _post()
        self.client.force_login(self.regular)
        resp = self.client.get(reverse("news:edit", args=[post.slug]))
        self.assertEqual(resp.status_code, 403)

    def test_non_staff_cannot_delete(self):
        post = _post()
        self.client.force_login(self.regular)
        resp = self.client.post(reverse("news:delete", args=[post.slug]))
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(NewsPost.objects.filter(pk=post.pk).exists())

    def test_staff_can_create(self):
        self.client.force_login(self.staff)
        resp = self.client.post(reverse("news:create"), {
            "title": "Staff Post", "summary": "", "body": "Some content.",
            "tags": "", "status": NewsPost.Status.PUBLISHED, "is_pinned": False,
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(NewsPost.objects.filter(title="Staff Post").exists())

    def test_staff_can_delete(self):
        post = _post()
        self.client.force_login(self.staff)
        resp = self.client.post(reverse("news:delete", args=[post.slug]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(NewsPost.objects.filter(pk=post.pk).exists())


class DraftVisibilityTests(TestCase):
    def setUp(self):
        self.staff = _user("staffer", is_staff=True)
        self.regular = _user("regular")
        self.draft = _post(title="Secret Draft", status=NewsPost.Status.DRAFT)
        self.published = _post(title="Public Post", status=NewsPost.Status.PUBLISHED)

    def test_draft_hidden_from_public_list(self):
        resp = self.client.get(reverse("news:list"))
        self.assertNotContains(resp, "Secret Draft")
        self.assertContains(resp, "Public Post")

    def test_draft_detail_404_for_anonymous(self):
        resp = self.client.get(reverse("news:detail", args=[self.draft.slug]))
        self.assertEqual(resp.status_code, 404)

    def test_draft_detail_404_for_non_staff(self):
        self.client.force_login(self.regular)
        resp = self.client.get(reverse("news:detail", args=[self.draft.slug]))
        self.assertEqual(resp.status_code, 404)

    def test_draft_detail_visible_to_staff(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse("news:detail", args=[self.draft.slug]))
        self.assertEqual(resp.status_code, 200)

    def test_published_detail_visible_to_everyone(self):
        resp = self.client.get(reverse("news:detail", args=[self.published.slug]))
        self.assertEqual(resp.status_code, 200)


class SlugUniquenessTests(TestCase):
    def test_duplicate_titles_get_unique_slugs(self):
        p1 = _post(title="Same Title")
        p2 = _post(title="Same Title")
        p3 = _post(title="Same Title")
        self.assertEqual(p1.slug, "same-title")
        self.assertNotEqual(p1.slug, p2.slug)
        self.assertNotEqual(p2.slug, p3.slug)

    def test_published_at_set_once(self):
        post = _post(status=NewsPost.Status.DRAFT)
        self.assertIsNone(post.published_at)
        post.status = NewsPost.Status.PUBLISHED
        post.save()
        first_published_at = post.published_at
        self.assertIsNotNone(first_published_at)

        post.title = "Updated title"
        post.save()
        self.assertEqual(post.published_at, first_published_at)


class PaginationTests(TestCase):
    def test_list_paginates_at_ten_per_page(self):
        for i in range(15):
            _post(title=f"Post {i}")

        resp = self.client.get(reverse("news:list"))
        self.assertEqual(len(resp.context["page_obj"]), 10)

        resp_page2 = self.client.get(reverse("news:list"), {"page": 2})
        self.assertEqual(len(resp_page2.context["page_obj"]), 5)


class SeoFieldTests(TestCase):
    def test_reading_time_minimum_one_and_scales(self):
        self.assertEqual(_post().reading_time, 1)
        self.assertEqual(_post(title="Long", body="word " * 450).reading_time, 3)

    def test_x_handle_normalised_on_save(self):
        post = _post(x_handle=" @agladiator ")
        post.refresh_from_db()
        self.assertEqual(post.x_handle, "agladiator")

    def test_defaults(self):
        post = _post()
        self.assertEqual(post.robots, NewsPost.Robots.INDEX)
        self.assertEqual(post.schema_type, NewsPost.SchemaType.NEWS_ARTICLE)
        self.assertEqual(post.language, "en")

    def test_fallback_chain(self):
        from .seo import build_seo
        post = _post(title="T", summary="S")
        seo = build_seo(post)
        self.assertEqual((seo["title"], seo["description"]), ("T", "S"))
        self.assertEqual((seo["social_title"], seo["social_description"]), ("T", "S"))
        post.meta_title, post.meta_description = "MT", "MD"
        seo = build_seo(post)
        self.assertEqual((seo["social_title"], seo["social_description"]), ("MT", "MD"))
        post.social_title, post.social_description = "ST", "SD"
        seo = build_seo(post)
        self.assertEqual((seo["social_title"], seo["social_description"]), ("ST", "SD"))


class SeoRenderTests(TestCase):
    def test_detail_renders_seo_and_jsonld(self):
        post = _post(title="Seo Post", meta_description="Custom desc", x_handle="@agl",
                     key_takeaway="The answer.")
        resp = self.client.get(reverse("news:detail", args=[post.slug]))
        self.assertContains(resp, '<meta name="description" content="Custom desc">', count=1)
        self.assertContains(resp, 'rel="canonical"')
        self.assertContains(resp, 'application/ld+json')
        self.assertContains(resp, '"@type": "NewsArticle"')
        self.assertContains(resp, "The answer.")
        self.assertNotContains(resp, 'content="noindex')

    def test_noindex_post_emits_robots_meta(self):
        post = _post(robots=NewsPost.Robots.NOINDEX)
        resp = self.client.get(reverse("news:detail", args=[post.slug]))
        self.assertContains(resp, '<meta name="robots" content="noindex, follow">')

    def test_jsonld_escapes_script_breakout(self):
        post = _post(title="x", meta_description="</script><script>alert(1)</script>")
        resp = self.client.get(reverse("news:detail", args=[post.slug]))
        self.assertNotContains(resp, "</script><script>alert(1)")

    def test_related_posts_exclude_drafts_and_self(self):
        post = _post(title="Main")
        pub = _post(title="Related Pub")
        draft = _post(title="Related Draft", status=NewsPost.Status.DRAFT)
        post.related_posts.add(pub, draft, post)
        resp = self.client.get(reverse("news:detail", args=[post.slug]))
        self.assertContains(resp, "Related Pub")
        self.assertNotContains(resp, "Related Draft")


class SeoGuardTests(TestCase):
    def _jsonld_count(self, post, client=None):
        resp = (client or self.client).get(reverse("news:detail", args=[post.slug]))
        return resp, resp.content.decode().count('"@type": "NewsArticle"')

    def test_article_jsonld_present_for_published_indexable(self):
        _, n = self._jsonld_count(_post())
        self.assertEqual(n, 1)

    def test_article_jsonld_omitted_for_noindex(self):
        _, n = self._jsonld_count(_post(robots=NewsPost.Robots.NOINDEX))
        self.assertEqual(n, 0)

    def test_article_jsonld_omitted_for_foreign_canonical(self):
        _, n = self._jsonld_count(_post(canonical_url="https://example.org/original/"))
        self.assertEqual(n, 0)

    def test_article_jsonld_omitted_for_draft(self):
        staff = _user("staffer2", is_staff=True)
        self.client.force_login(staff)
        _, n = self._jsonld_count(_post(status=NewsPost.Status.DRAFT))
        self.assertEqual(n, 0)

    def test_faq_jsonld_only_with_items(self):
        post = _post()
        resp, _ = self._jsonld_count(post)
        self.assertNotContains(resp, "FAQPage")
        post.faq_items.create(question="Why?", answer="Because.")
        resp, _ = self._jsonld_count(post)
        self.assertContains(resp, "FAQPage")
        self.assertContains(resp, "Why?")


class ReadingTimeMarkdownTests(TestCase):
    def test_markdown_syntax_not_counted(self):
        # 200 real words plus 300 markdown-only tokens must still be 1 minute.
        body = "word " * 200 + "# " * 100 + "* " * 100 + "> " * 100
        self.assertEqual(NewsPost(body=body).reading_time, 1)

    def test_link_url_not_counted(self):
        body = "[" + "word " * 199 + "end](https://example.com/a b c d e f)"
        self.assertEqual(NewsPost(body=body).reading_time, 1)


class VisibleDatesAndAbsoluteUrlTests(TestCase):
    def test_author_published_and_last_updated_visible(self):
        from datetime import datetime, timezone as dt_tz
        author = _user("writer")
        post = _post(author=author, last_updated=datetime(2026, 5, 4, 12, 0, tzinfo=dt_tz.utc))
        html = self.client.get(reverse("news:detail", args=[post.slug])).content.decode()
        self.assertIn("writer", html)
        self.assertIn(f'<time datetime="{post.published_at.isoformat()}"', html)
        self.assertIn("updated <time datetime=\"2026-05-04T12:00:00+00:00\"", html)

    def test_last_updated_hidden_when_unset(self):
        post = _post()
        resp = self.client.get(reverse("news:detail", args=[post.slug]))
        self.assertNotContains(resp, "updated <time")

    def test_images_absolute_and_dates_have_offset(self):
        post = _post(featured_image="news/2026/05/pic.png", featured_image_alt="Pic")
        html = self.client.get(reverse("news:detail", args=[post.slug])).content.decode()
        url = settings.SITE_URL.rstrip("/") + "/media/news/2026/05/pic.png"
        self.assertIn(f'property="og:image" content="{url}"', html)
        self.assertIn(f'name="twitter:image" content="{url}"', html)
        self.assertIn(f'"datePublished": "{post.published_at.isoformat()}"', html)
        self.assertIn('+00:00"', html)
