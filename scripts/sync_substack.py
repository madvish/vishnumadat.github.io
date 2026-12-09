"""Sync published Substack articles into blog.html and data/articles.json."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


DEFAULT_SUBSTACK_URL = "https://vishnu0.substack.com"
PUBLICATION_LABEL = "FOG & Clarity"
DEFAULT_COVER_IMAGE = "fog-clarity-logo.png"
START_MARKER = "<!-- SUBSTACK_ARTICLES:START -->"
END_MARKER = "<!-- SUBSTACK_ARTICLES:END -->"
USER_AGENT = "Mozilla/5.0 (compatible; SubstackSync/1.0; +https://vishnumadat.github.io)"

TAG_CATEGORY_RULES: list[tuple[set[str], str]] = [
    (
        {
            "global macro",
            "macro economics",
            "macroeconomics",
            "macro",
            "economics",
            "boj",
            "fed",
            "interest rates",
            "fx",
            "currency market",
            "dxy",
            "dollar",
            "yen",
            "central banks",
            "monetary policy",
        },
        "Macro Analysis",
    ),
    (
        {
            "finance",
            "us debt",
            "equities",
            "nifty",
            "india markets",
            "global markets",
            "investing",
            "valuation",
            "credit",
            "bonds",
            "fixed income",
        },
        "Finance",
    ),
    (
        {
            "personal",
            "travel",
            "life",
            "psychology",
            "trading psychology",
            "reflection",
        },
        "Personal",
    ),
]


def _http_get(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    no_tags = re.sub(r"<[^>]+>", " ", unescaped)
    return re.sub(r"\s+", " ", no_tags).strip()


def derive_tag(post_tags: list[str], existing_tag: str | None = None) -> str:
    """Return preserved tag or map Substack post tags to a concise card category."""
    if existing_tag and existing_tag.strip():
        return existing_tag.strip()

    normalized = [t.strip().lower() for t in post_tags if t and t.strip()]
    for keywords, category in TAG_CATEGORY_RULES:
        if any(tag in keywords for tag in normalized):
            return category

    for tag in post_tags:
        cleaned = tag.strip()
        if cleaned:
            return cleaned[:1].upper() + cleaned[1:]

    return "Market Insights"


def fetch_archive_posts(base_url: str, timeout: int = 20) -> list[dict]:
    """Fetch all published posts from Substack's public archive JSON endpoint."""
    base_url = base_url.rstrip("/")
    all_posts: list[dict] = []
    limit = 25
    cursor: str | None = None
    seen_urls: set[str] = set()

    for _ in range(40):  # Safety cap: up to 1,000 posts
        api_url = f"{base_url}/api/v1/archive?sort=new&limit={limit}"
        if cursor:
            api_url += f"&cursor={urllib.parse.quote(cursor)}"
        payload = json.loads(_http_get(api_url, timeout=timeout).decode("utf-8"))
        batch = payload.get("posts") if isinstance(payload, dict) else payload
        if not isinstance(batch, list) or not batch:
            break

        for item in batch:
            if not isinstance(item, dict):
                continue
            title = _clean_text(item.get("title"))
            url = (item.get("canonical_url") or "").strip()
            if not url and item.get("slug"):
                url = f"{base_url}/p/{item['slug']}"
            if not title or not url or url in seen_urls:
                continue

            seen_urls.add(url)
            subtitle = _clean_text(item.get("subtitle")) or _clean_text(
                item.get("description")
            )
            cover_image = (item.get("cover_image") or "").strip() or DEFAULT_COVER_IMAGE
            raw_tags = item.get("postTags") or []
            tags = [
                t.get("name", "").strip()
                for t in raw_tags
                if isinstance(t, dict) and t.get("name")
            ]

            all_posts.append(
                {
                    "slug": (item.get("slug") or url.rstrip("/").split("/")[-1]).strip(),
                    "title": title,
                    "subtitle": subtitle,
                    "url": url,
                    "cover_image": cover_image,
                    "published_at": (item.get("post_date") or "").strip(),
                    "tags": tags,
                }
            )

        next_cursor = payload.get("nextCursor") if isinstance(payload, dict) else None
        if not next_cursor or len(batch) < limit:
            break
        cursor = str(next_cursor)

    return all_posts


def _parse_pub_date(pub_date: str | None) -> str:
    if not pub_date:
        return ""
    try:
        dt = parsedate_to_datetime(pub_date.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError):
        return pub_date.strip()


def _extract_first_image(html_body: str | None) -> str:
    if not html_body:
        return ""
    match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', html_body, re.IGNORECASE)
    return html.unescape(match.group(1)).strip() if match else ""


def parse_rss_xml(xml_bytes: bytes, base_url: str = DEFAULT_SUBSTACK_URL) -> list[dict]:
    """Parse Substack RSS XML into normalized post dicts."""
    root = ET.fromstring(xml_bytes)
    content_ns = "{http://purl.org/rss/1.0/modules/content/}encoded"
    posts: list[dict] = []
    seen_urls: set[str] = set()

    for item in root.findall("./channel/item"):
        title = _clean_text(item.findtext("title"))
        url = (item.findtext("link") or "").strip()
        if not title or not url or url in seen_urls:
            continue
        seen_urls.add(url)

        subtitle = _clean_text(item.findtext("description"))
        enclosure = item.find("enclosure")
        cover_image = ""
        if enclosure is not None:
            cover_image = (enclosure.attrib.get("url") or "").strip()
        if not cover_image:
            cover_image = _extract_first_image(item.findtext(content_ns))
        if not cover_image:
            cover_image = DEFAULT_COVER_IMAGE

        tags = [
            _clean_text(c.text)
            for c in item.findall("category")
            if _clean_text(c.text)
        ]

        posts.append(
            {
                "slug": url.rstrip("/").split("/")[-1],
                "title": title,
                "subtitle": subtitle,
                "url": url,
                "cover_image": cover_image,
                "published_at": _parse_pub_date(item.findtext("pubDate")),
                "tags": tags,
            }
        )

    return posts


def fetch_rss_posts(base_url: str, timeout: int = 20) -> list[dict]:
    """Fetch published posts from Substack's RSS feed."""
    feed_url = f"{base_url.rstrip('/')}/feed"
    return parse_rss_xml(_http_get(feed_url, timeout=timeout), base_url=base_url)


def fetch_substack_posts(base_url: str = DEFAULT_SUBSTACK_URL, timeout: int = 20) -> list[dict]:
    """Fetch Substack posts, preferring the archive API and falling back to RSS."""
    try:
        posts = fetch_archive_posts(base_url, timeout=timeout)
        if posts:
            return posts
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
        print(f"Archive API fetch failed ({exc}); falling back to RSS feed.", file=sys.stderr)

    return fetch_rss_posts(base_url, timeout=timeout)


def load_existing_tags(articles_json_path: Path, blog_html_path: Path) -> dict[str, str]:
    """Load existing URL -> display tag mappings from data/articles.json and blog.html."""
    tags_by_url: dict[str, str] = {}

    if blog_html_path.exists():
        html_text = blog_html_path.read_text(encoding="utf-8")
        card_pattern = re.compile(
            r'<article\s+class="blog-card[^"]*"[^>]*>.*?'
            r'<span\s+class="work-tag">(.*?)</span>.*?'
            r'<a\s+href="([^"]+)"[^>]*class="work-link"',
            re.DOTALL,
        )
        for tag_raw, url_raw in card_pattern.findall(html_text):
            tag = _clean_text(tag_raw)
            url = html.unescape(url_raw).strip()
            if tag and url:
                tags_by_url[url] = tag

    if articles_json_path.exists():
        try:
            data = json.loads(articles_json_path.read_text(encoding="utf-8"))
            for item in data.get("articles", []):
                url = (item.get("url") or "").strip()
                tag = (item.get("tag") or "").strip()
                if url and tag:
                    tags_by_url[url] = tag
        except (json.JSONDecodeError, AttributeError):
            pass

    return tags_by_url


def _sort_key(post: dict) -> tuple[float, str]:
    raw = post.get("published_at") or ""
    if raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return (dt.timestamp(), post.get("slug", ""))
        except ValueError:
            pass
    return (0.0, post.get("slug", ""))


def build_articles_list(posts: list[dict], existing_tags: dict[str, str]) -> list[dict]:
    """Normalize, deduplicate, sort newest-first, and assign display category tags."""
    deduped_posts: list[dict] = []
    seen_urls: set[str] = set()
    for post in posts:
        url = (post.get("url") or "").strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        deduped_posts.append(post)

    sorted_posts = sorted(deduped_posts, key=_sort_key, reverse=True)
    articles: list[dict] = []

    for post in sorted_posts:
        url = (post.get("url") or "").strip()
        articles.append(
            {
                "slug": post.get("slug") or url.rstrip("/").split("/")[-1],
                "title": post["title"],
                "subtitle": post.get("subtitle", ""),
                "url": url,
                "cover_image": post.get("cover_image") or DEFAULT_COVER_IMAGE,
                "published_at": post.get("published_at", ""),
                "tag": derive_tag(post.get("tags", []), existing_tags.get(url)),
                "publication": PUBLICATION_LABEL,
            }
        )

    return articles


def render_articles_html(articles: list[dict]) -> str:
    """Render blog-card HTML blocks matching blog.html structure."""
    blocks: list[str] = []
    for idx, article in enumerate(articles, start=1):
        title_esc = html.escape(article["title"], quote=True)
        subtitle_esc = html.escape(article["subtitle"], quote=True)
        url_esc = html.escape(article["url"], quote=True)
        img_esc = html.escape(article["cover_image"], quote=True)
        tag_esc = html.escape(article["tag"], quote=True)
        pub_esc = html.escape(article.get("publication", PUBLICATION_LABEL), quote=True)

        block = (
            f'          <!-- Article {idx} -->\n'
            f'          <article class="blog-card reveal" id="blog-{idx}">\n'
            f'            <div class="blog-card-image">\n'
            f'              <img src="{img_esc}" alt="{title_esc}" style="width: 100%; height: 100%; object-fit: cover;">\n'
            f'            </div>\n'
            f'            <div class="blog-card-body">\n'
            f'              <div class="blog-meta">\n'
            f'                <span class="work-tag">{tag_esc}</span>\n'
            f'                <span class="dot"></span>\n'
            f'                <span>{pub_esc}</span>\n'
            f'              </div>\n'
            f'              <h3>{title_esc}</h3>\n'
            f'              <p>{subtitle_esc}</p>\n'
            f'              <a href="{url_esc}" class="work-link" target="_blank" rel="noopener noreferrer">Read on Substack →</a>\n'
            f'            </div>\n'
            f'          </article>'
        )
        blocks.append(block)

    return f"{START_MARKER}\n\n" + "\n\n".join(blocks) + f"\n\n          {END_MARKER}"


def update_blog_html_content(original_html: str, articles: list[dict]) -> str:
    """Return updated blog.html content with synced article cards."""
    rendered = render_articles_html(articles)

    if START_MARKER in original_html and END_MARKER in original_html:
        pattern = re.compile(
            re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER),
            re.DOTALL,
        )
        return pattern.sub(lambda _: rendered, original_html, count=1)

    grid_pattern = re.compile(
        r'(<div\s+class="blog-grid">\s*)(.*?)(\s*</div>\s*</div>\s*</section>)',
        re.DOTALL,
    )
    match = grid_pattern.search(original_html)
    if not match:
        raise ValueError("Could not find <div class=\"blog-grid\"> container in blog.html")

    return (
        original_html[: match.start()]
        + f'<div class="blog-grid">\n          {rendered}\n        </div>\n      </div>\n    </section>'
        + original_html[match.end() :]
    )


def sync(
    repo_root: Path,
    substack_url: str = DEFAULT_SUBSTACK_URL,
    dry_run: bool = False,
) -> tuple[list[dict], bool]:
    """Fetch Substack articles and update data/articles.json and blog.html."""
    blog_html_path = repo_root / "blog.html"
    articles_json_path = repo_root / "data" / "articles.json"

    existing_tags = load_existing_tags(articles_json_path, blog_html_path)
    posts = fetch_substack_posts(substack_url)
    if not posts:
        raise RuntimeError(f"No posts returned from {substack_url}")

    articles = build_articles_list(posts, existing_tags)

    original_html = blog_html_path.read_text(encoding="utf-8")
    updated_html = update_blog_html_content(original_html, articles)

    json_payload = json.dumps(
        {"source": substack_url.rstrip("/"), "articles": articles},
        indent=2,
        ensure_ascii=False,
    ) + "\n"
    original_json = (
        articles_json_path.read_text(encoding="utf-8")
        if articles_json_path.exists()
        else ""
    )

    changed = (updated_html != original_html) or (json_payload != original_json)

    if not dry_run:
        if updated_html != original_html:
            blog_html_path.write_text(updated_html, encoding="utf-8")
        if json_payload != original_json:
            articles_json_path.parent.mkdir(parents=True, exist_ok=True)
            articles_json_path.write_text(json_payload, encoding="utf-8")

    return articles, changed


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Substack articles to blog.html")
    parser.add_argument(
        "--substack-url",
        default=DEFAULT_SUBSTACK_URL,
        help="Base Substack publication URL",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and render without writing files",
    )
    args = parser.parse_args()

    articles, changed = sync(
        repo_root=args.repo_root,
        substack_url=args.substack_url,
        dry_run=args.dry_run,
    )
    print(f"Synced {len(articles)} Substack articles (changed={changed}).")
    for idx, article in enumerate(articles, start=1):
        print(f"  {idx}. [{article['tag']}] {article['title']} -> {article['url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
