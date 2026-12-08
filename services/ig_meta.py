"""Instagram captions and usernames, fetched without logging in.

saveinsta.to (services/ig_stories.py) hands back the media only, so the post's
text and its account come from Instagram itself, fetched while the media
downloads:

- Posts and reels: /api/v1/oembed, a small JSON reply with the username
  (author_name), the profile link and the full caption (title). If that is
  refused, the post page as a link-preview crawler sees it: og:description
  names the account and og:title quotes the caption (Instagram may cut it
  short). Link previews have to work for every chat app's servers, which makes
  that page the last one Instagram would lock away.
- Stories: the username is in the link itself.
- Highlights: their links name no account, but the crawler page's og:title
  reads "<highlight title> = @<username>".

Nothing here raises. A blocked or changed endpoint costs the caption, never
the download.
"""

from __future__ import annotations

import html
import logging
import re

from curl_cffi.requests import AsyncSession

from platforms import Platform
from services import ig_stories
from utils.captions import PostMeta, account

logger = logging.getLogger(__name__)

_OEMBED_URL = "https://www.instagram.com/api/v1/oembed/"
_BROWSER = "chrome136"
_CRAWLER_HEADERS = {
    "User-Agent": "facebookexternalhit/1.1",
    "Accept-Language": "en-US,en;q=0.9",
}
_TIMEOUT = 10

_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*"([^"]*)"')
# og:description: '386K likes, 11K comments - instagram on February 22, 2017: "…"'
_DESC_USER_RE = re.compile(r"(?:^|- )([A-Za-z0-9._]{1,30}) on \w")
# og:title: 'Instagram on Instagram: "Surprise! …"'
_TITLE_CAPTION_RE = re.compile(r' on Instagram: "(.*)', re.S)
# A highlight's og:title: 'Rare = @selenagomez'
_TRAILING_USER_RE = re.compile(r"@([A-Za-z0-9._]{1,30})\s*$")

_session: AsyncSession | None = None


def _get_session() -> AsyncSession:
    global _session
    if _session is None:
        _session = AsyncSession(impersonate=_BROWSER, timeout=_TIMEOUT)
    return _session


async def close_client() -> None:
    global _session
    if _session is not None:
        await _session.close()
        _session = None


def _og_tags(page: str) -> dict[str, str]:
    """The page's og:* meta tags, whatever order their attributes come in."""
    tags: dict[str, str] = {}
    for tag in _META_TAG_RE.findall(page):
        attrs = dict(_ATTR_RE.findall(tag))
        prop = attrs.get("property") or attrs.get("name") or ""
        if prop.startswith("og:") and "content" in attrs:
            tags.setdefault(prop, html.unescape(attrs["content"]))
    return tags


async def _crawler_tags(url: str) -> dict[str, str]:
    try:
        resp = await _get_session().get(url, headers=_CRAWLER_HEADERS)
    except Exception as e:
        logger.info("instagram meta: crawler page error: %s", e)
        return {}
    if resp.status_code != 200:
        logger.info("instagram meta: crawler page HTTP %s", resp.status_code)
        return {}
    return _og_tags(resp.text)


async def _from_oembed(post_url: str) -> PostMeta:
    try:
        resp = await _get_session().get(_OEMBED_URL, params={"url": post_url})
    except Exception as e:
        logger.info("instagram meta: oembed error: %s", e)
        return PostMeta()
    if resp.status_code != 200:
        logger.info("instagram meta: oembed HTTP %s", resp.status_code)
        return PostMeta()
    try:
        data = resp.json()
    except ValueError:
        logger.info("instagram meta: oembed answered without JSON")
        return PostMeta()
    if not isinstance(data, dict):
        return PostMeta()
    caption = data.get("title") if isinstance(data.get("title"), str) else None
    return PostMeta(text=caption or None).or_else(account(Platform.INSTAGRAM, data.get("author_name")))


async def _from_crawler(post_url: str) -> PostMeta:
    tags = await _crawler_tags(post_url)
    user = _DESC_USER_RE.search(tags.get("og:description", ""))
    caption_m = _TITLE_CAPTION_RE.search(tags.get("og:title", ""))
    caption = caption_m.group(1).removesuffix('"') if caption_m else None
    return PostMeta(text=caption or None).or_else(account(Platform.INSTAGRAM, user and user.group(1)))


async def fetch_post_meta(url: str) -> PostMeta:
    """Caption and account for a post or reel link; empty if Instagram won't say."""
    post_url = ig_stories.canonical_post_url(url)
    if not post_url:
        return PostMeta()
    meta = await _from_oembed(post_url)
    if not meta.author:
        meta = meta.or_else(await _from_crawler(post_url))
    if not meta.author:
        logger.info("instagram meta: no account found for %s", post_url)
    return meta


async def fetch_story_meta(url: str) -> PostMeta:
    """The account behind a story, and a highlight's title as its text."""
    if owner := ig_stories.story_owner(url):
        return account(Platform.INSTAGRAM, owner)
    target = ig_stories.highlight_url(url)
    if not target:
        return PostMeta()
    title = (await _crawler_tags(target)).get("og:title", "").strip()
    user = _TRAILING_USER_RE.search(title)
    if not user:
        logger.info("instagram meta: no account in highlight title %r", title[:80])
        return PostMeta()
    name = title[: user.start()].rstrip(" =•·|-–—:").strip()
    return PostMeta(text=name or None).or_else(account(Platform.INSTAGRAM, user.group(1)))
