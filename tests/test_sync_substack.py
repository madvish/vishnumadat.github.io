import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BASE_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sync_substack


SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <item>
      <title>+50bps, what next?</title>
      <description>Rupee, Equity, debt, commodities...what&#8217;s next?</description>
      <link>https://vishnu0.substack.com/p/50bps-what-next</link>
      <pubDate>Mon, 07 Dec 2026 14:41:41 GMT</pubDate>
      <enclosure url="https://example.com/cover.png" length="0" type="image/png" />
    </item>
    <item>
      <title>Inline &amp; Fallback</title>
      <description>&lt;p&gt;Clean &lt;b&gt;summary&lt;/b&gt;&lt;/p&gt;</description>
      <link>https://vishnu0.substack.com/p/inline-fallback</link>
      <pubDate>Tue, 08 Dec 2026 10:00:00 GMT</pubDate>
      <content:encoded>&lt;p&gt;Body&lt;/p&gt;&lt;img src="https://example.com/inline.jpg" /&gt;</content:encoded>
    </item>
  </channel>
</rss>
"""


class TestSyncSubstack(unittest.TestCase):
    def test_derive_tag_preserves_existing_and_maps_keywords(self):
        self.assertEqual(
            sync_substack.derive_tag(["Global macro"], existing_tag="Finance"),
            "Finance",
        )
        self.assertEqual(
            sync_substack.derive_tag(["Equities", "Global macro"]),
            "Macro Analysis",
        )
        self.assertEqual(
            sync_substack.derive_tag(["Equities", "Nifty"]),
            "Finance",
        )
        self.assertEqual(
            sync_substack.derive_tag(["Psychology"]),
            "Personal",
        )
        self.assertEqual(
            sync_substack.derive_tag([]),
            "Market Insights",
        )

    def test_parse_rss_xml_extracts_images_and_text(self):
        posts = sync_substack.parse_rss_xml(SAMPLE_RSS)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["cover_image"], "https://example.com/cover.png")
        self.assertEqual(
            posts[0]["subtitle"], "Rupee, Equity, debt, commodities...what’s next?"
        )
        self.assertEqual(posts[1]["title"], "Inline & Fallback")
        self.assertEqual(posts[1]["subtitle"], "Clean summary")
        self.assertEqual(posts[1]["cover_image"], "https://example.com/inline.jpg")

    def test_build_articles_list_sorts_newest_first_and_dedupes(self):
        posts = [
            {
                "slug": "older",
                "title": "Older",
                "subtitle": "Old",
                "url": "https://vishnu0.substack.com/p/older",
                "cover_image": "a.png",
                "published_at": "2026-08-26T14:23:58Z",
                "tags": [],
            },
            {
                "slug": "newer",
                "title": "Newer",
                "subtitle": "New",
                "url": "https://vishnu0.substack.com/p/newer",
                "cover_image": "b.png",
                "published_at": "2026-12-07T14:41:41Z",
                "tags": ["Global macro"],
            },
            {
                "slug": "newer-dup",
                "title": "Newer",
                "subtitle": "New",
                "url": "https://vishnu0.substack.com/p/newer",
                "cover_image": "b.png",
                "published_at": "2026-12-07T14:41:41Z",
                "tags": ["Global macro"],
            },
        ]
        articles = sync_substack.build_articles_list(
            posts,
            {"https://vishnu0.substack.com/p/older": "Personal"},
        )
        self.assertEqual([a["slug"] for a in articles], ["newer", "older"])
        self.assertEqual(articles[0]["tag"], "Macro Analysis")
        self.assertEqual(articles[1]["tag"], "Personal")

    def test_sync_updates_blog_html_and_is_idempotent(self):
        initial_html = (
            "<main>\n"
            '  <section class="blog-section">\n'
            '    <div class="container">\n'
            '      <div class="blog-grid">\n'
            '        <article class="blog-card reveal" id="blog-1">\n'
            '          <div class="blog-card-body">\n'
            '            <div class="blog-meta"><span class="work-tag">Personal</span></div>\n'
            '            <a href="https://vishnu0.substack.com/p/old" class="work-link">Read</a>\n'
            "          </div>\n"
            "        </article>\n"
            "      </div>\n"
            "    </div>\n"
            "  </section>\n"
            "</main>\n"
        )
        mock_posts = [
            {
                "slug": "old",
                "title": "Old <Post>",
                "subtitle": "Sub & details",
                "url": "https://vishnu0.substack.com/p/old",
                "cover_image": "old.png",
                "published_at": "2026-08-26T14:23:58Z",
                "tags": [],
            },
            {
                "slug": "new",
                "title": "+50bps, what next?",
                "subtitle": "Rupee & rates",
                "url": "https://vishnu0.substack.com/p/new",
                "cover_image": "new.png",
                "published_at": "2026-12-07T14:41:41Z",
                "tags": ["Global macro"],
            },
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "blog.html").write_text(initial_html, encoding="utf-8")

            with patch.object(sync_substack, "fetch_substack_posts", return_value=mock_posts):
                articles, changed_1 = sync_substack.sync(root)
                _, changed_2 = sync_substack.sync(root)

            self.assertTrue(changed_1)
            self.assertFalse(changed_2)
            self.assertEqual(len(articles), 2)

            rendered_html = (root / "blog.html").read_text(encoding="utf-8")
            self.assertIn(sync_substack.START_MARKER, rendered_html)
            self.assertIn("+50bps, what next?", rendered_html)
            self.assertIn("Old &lt;Post&gt;", rendered_html)
            self.assertIn("Sub &amp; details", rendered_html)
            self.assertIn('<span class="work-tag">Personal</span>', rendered_html)

            data = json.loads((root / "data" / "articles.json").read_text(encoding="utf-8"))
            self.assertEqual(data["articles"][0]["slug"], "new")
            self.assertEqual(data["articles"][1]["tag"], "Personal")


if __name__ == "__main__":
    unittest.main()
