"""TikTok posts straight from TikTok's own web page — photos at full resolution.

Every post page embeds the post's metadata as JSON (the
``__UNIVERSAL_DATA_FOR_REHYDRATION__`` script → ``webapp.video-detail``):

* **Photo posts** list their slides as the original uploads — full resolution
  (2160×3840 is common), no watermark — on signed CDN URLs that need no cookies
  or Referer, so Telegram's servers can fetch them too.
* **Videos** list every encoding, on URLs tied to the page's ``tt_chain_token``
  cookie; those are downloaded through the same session and uploaded.

Only ``/@user/video/<id>`` is rendered with that JSON — ``/@user/photo/<id>`` is
filled in client-side — so photo posts are fetched through their /video/ URL.

Getting the page takes two tricks, both also used by yt-dlp:

* TikTok's Akamai edge refuses some exact browser fingerprints outright
  (``x-cache: TCP_DENIED``; in 2026-12 that was curl_cffi's chrome142 and
  newer). A few random junk headers make the fingerprint unique, which gets
  through; if one browser is still refused, another family is tried.
* Cloud IPs may be shown a proof-of-work page first. Its answer is the number
  whose SHA-256, appended to a given prefix, equals a given digest; it is sent
  back in a cookie, the way the page's own script would.

Like the other third-party paths, everything here degrades to "nothing found"
(and logs why) so the caller can fall back to the next source.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from curl_cffi.requests import AsyncSession

logger = logging.getLogger(__name__)

# Desktop browsers only: mobile fingerprints get a page without the post JSON.
# Different families, so a fingerprint TikTok starts refusing isn't fatal.
_BROWSERS = ("chrome136", "safari184", "firefox147")
_PAGE_TIMEOUT = 20
_MEDIA_TIMEOUT = 300
_REFERER = "https://www.tiktok.com/"

# /@user/video/<id>, /@user/photo/<id>, /share/video/<id>, /v/<id>,
# /embed/v2/<id>, /player/v1/<id>
_POST_URL_RE = re.compile(
    r"tiktok\.com/(?:@(?P<user>[^/?#]*)/(?P<kind>video|photo)|share/video|v|embed(?:/v2)?|player/v1)"
    r"/(?P<id>\d+)",
    re.I,
)
# Share links redirect to a post; they carry no id of their own.
_SHARE_URL_RE = re.compile(r"(?:\b(?:vm|vt)\.tiktok\.com/|tiktok\.com/t/)", re.I)
_UNIVERSAL_DATA_RE = re.compile(
    r'<script[^>]+\bid="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.S
)

# webapp.video-detail statusCode values that mean TikTok said no for good.
_PRIVATE_STATUSES = {10216, 10222}  # private post / private account

# The challenge is a SHA-256 proof of work over at most this many candidates.
_CHALLENGE_MAX = 1_000_000

# Only formats Telegram shows as photos; anything else tries the next URL.
_IMAGE_EXTS = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}

# Why TikTok refused a post, for the caller to word the error.
REFUSED_PRIVATE = "private"
REFUSED_LOGIN = "login"
REFUSED_UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class PostRef:
    post_id: str
    user: str | None
    # The link itself says photo post (/photo/<id>), before any request.
    photo_link: bool


def parse_post_url(url: str) -> PostRef | None:
    """The post a TikTok URL points at, or None (share links, profiles, …)."""
    m = _POST_URL_RE.search(url)
    if not m:
        return None
    return PostRef(
        post_id=m.group("id"),
        user=m.group("user") or None,
        photo_link=(m.group("kind") or "").lower() == "photo",
    )


def is_share_url(url: str) -> bool:
    """vm./vt.tiktok.com/… and tiktok.com/t/… links, which redirect to a post."""
    return bool(_SHARE_URL_RE.search(url))


@dataclass
class TikTokPost:
    """What the post page says about one post."""

    post_id: str
    item: dict[str, Any]
    refusal: str | None = None

    @property
    def title(self) -> str | None:
        desc = self.item.get("desc") or (self.item.get("imagePost") or {}).get("title")
        if not isinstance(desc, str):
            return None
        return desc.strip() or None

    @property
    def author(self) -> str | None:
        """The poster's username (uniqueId) — what TikTok shows as @username."""
        author = self.item.get("author")
        name = author.get("uniqueId") if isinstance(author, dict) else author
        if not isinstance(name, str):
            return None
        return name.strip() or None

    @property
    def is_photo_post(self) -> bool:
        return bool(self.image_url_lists())

    def image_url_lists(self) -> list[list[str]]:
        """Each slide's URLs, in post order. imageURL is the original upload
        (its pixels match imageWidth × imageHeight); the hosts differ only."""
        out: list[list[str]] = []
        for img in (self.item.get("imagePost") or {}).get("images") or []:
            if not isinstance(img, dict):
                continue
            urls = (img.get("imageURL") or {}).get("urlList") or []
            urls = [u for u in urls if isinstance(u, str) and u.startswith("http")]
            if urls:
                out.append(urls)
        return out

    def video_urls(self) -> list[str]:
        """Play URLs best-first: H.264 before H.265 (iOS needs H.264), then the
        largest frame, then the highest bitrate; the watermarked download
        address comes last."""
        video = self.item.get("video") or {}
        variants: list[tuple[bool, int, int, list[str]]] = []
        for b in video.get("bitrateInfo") or []:
            if not isinstance(b, dict):
                continue
            play = b.get("PlayAddr") or {}
            variants.append((
                not str(b.get("CodecType") or "").startswith("h264"),
                -_int(play.get("Width")) * _int(play.get("Height")),
                -_int(b.get("Bitrate")),
                play.get("UrlList") or [],
            ))
        variants.sort(key=lambda v: v[:3])
        urls = [u for v in variants for u in v[3]]
        urls += [video.get("playAddr"), video.get("downloadAddr")]
        # www.tiktok.com/aweme/v1/play/ links answer with an HTML page, not media.
        return list(dict.fromkeys(
            u for u in urls
            if isinstance(u, str) and u.startswith("http") and urlparse(u).hostname != "www.tiktok.com"
        ))


def _int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _junk_headers() -> dict[str, str]:
    """Random header names/values that make each request's fingerprint unique;
    Akamai refuses some exact browser fingerprints, not the browser itself.
    No vowels, so a real header name can't come out of it."""

    def letters(lo: int, hi: int) -> str:
        return "".join(random.choices("bcdfghjklmnpqrstvwxz", k=random.randint(lo, hi)))

    return {letters(8, 24): letters(16, 32) for _ in range(random.randint(2, 8))}


def _universal_scope(html: str) -> dict[str, Any] | None:
    m = _UNIVERSAL_DATA_RE.search(html)
    if not m:
        return None
    try:
        scope = json.loads(m.group(1)).get("__DEFAULT_SCOPE__")
    except (ValueError, AttributeError):
        return None
    return scope if isinstance(scope, dict) else None


def _element_class(html: str, element_id: str) -> str | None:
    """The class attribute of the tag with the given id (attributes in any order)."""
    tag = re.search(rf"""<[a-z][^>]*\bid=["']{re.escape(element_id)}["'][^>]*>""", html, re.I)
    if not tag:
        return None
    cls = re.search(r"""\bclass=["']([^"']*)["']""", tag.group(0), re.I)
    return cls.group(1) if cls else None


def solve_challenge(html: str) -> dict[str, str] | None:
    """Cookies answering TikTok's proof-of-work page, or None if html isn't one.

    The page carries base64 JSON in #cs's class: v.a is a prefix, v.c the
    SHA-256 digest of prefix + some decimal number ≤ 1,000,000. The answer goes
    back as d = base64(number), the whole JSON re-encoded into the cookie named
    by #wci's class. #rci/#rs optionally name and hold a second cookie.
    """
    raw = _element_class(html, "cs")
    cookie_name = _element_class(html, "wci")
    if not raw or not cookie_name:
        return None
    try:
        data = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))
        prefix = base64.b64decode(data["v"]["a"])
        expected = base64.b64decode(data["v"]["c"])
    except (ValueError, KeyError, TypeError, binascii.Error) as e:
        logger.info("tiktok web: unreadable challenge (%s)", e)
        return None

    base = hashlib.sha256(prefix)
    for n in range(_CHALLENGE_MAX + 1):
        h = base.copy()
        h.update(str(n).encode())
        if h.digest() == expected:
            break
    else:
        logger.info("tiktok web: challenge has no answer below %d", _CHALLENGE_MAX)
        return None

    data["d"] = base64.b64encode(str(n).encode()).decode()
    cookies = {
        cookie_name: base64.b64encode(json.dumps(data, separators=(",", ":")).encode()).decode()
    }
    extra_name, extra_value = _element_class(html, "rci"), _element_class(html, "rs")
    if extra_name and extra_value:
        cookies[extra_name] = extra_value
    return cookies


class TikTokWebClient:
    """One long-lived Chrome-impersonating session: TikTok's cookies from the
    page (tt_chain_token) are what its video URLs are checked against."""

    def __init__(self) -> None:
        self._session = AsyncSession(impersonate=_BROWSERS[0], timeout=_PAGE_TIMEOUT)

    async def close(self) -> None:
        await self._session.close()

    async def fetch_post(self, ref: PostRef) -> TikTokPost | None:
        """The post's page data; None when no browser got usable data."""
        page_url = f"https://www.tiktok.com/@{ref.user or '_'}/video/{ref.post_id}"
        for browser in _BROWSERS:
            resp = await self._get_page(page_url, browser)
            if resp is None:
                return None  # network trouble — another fingerprint won't fix it
            if urlparse(str(resp.url)).path.rstrip("/") == "/login":
                logger.info("tiktok web: TikTok wants a login for post %s", ref.post_id)
                return TikTokPost(ref.post_id, {}, refusal=REFUSED_LOGIN)
            scope = _universal_scope(resp.text)
            if scope is None:
                scope = await self._answer_challenge(page_url, browser, resp.text)
            if scope is not None:
                return self._post_from_scope(ref.post_id, scope)
            logger.info(
                "tiktok web: %s got no post data (HTTP %s, x-cache=%r, %d bytes)",
                browser, resp.status_code, resp.headers.get("x-cache", "")[:40], len(resp.text),
            )
        return None

    @staticmethod
    def _post_from_scope(post_id: str, scope: dict[str, Any]) -> TikTokPost | None:
        detail = scope.get("webapp.video-detail")
        if not isinstance(detail, dict):
            logger.info("tiktok web: page has no post detail (scopes=%s)", sorted(scope))
            return None
        status = _int(detail.get("statusCode"))
        item = (detail.get("itemInfo") or {}).get("itemStruct") or {}
        if status in _PRIVATE_STATUSES:
            logger.info("tiktok web: post %s is private (status %s)", post_id, status)
            return TikTokPost(post_id, {}, refusal=REFUSED_PRIVATE)
        if status != 0 or not isinstance(item, dict) or not item:
            logger.info(
                "tiktok web: post %s unavailable (status %s, msg %r)",
                post_id, status, detail.get("statusMsg"),
            )
            return TikTokPost(post_id, {}, refusal=REFUSED_UNAVAILABLE)
        post = TikTokPost(post_id, item)
        if not post.is_photo_post and not post.video_urls():
            # Age-restricted posts come back without media until logged in.
            if item.get("isContentClassified"):
                logger.info("tiktok web: post %s is age-restricted", post_id)
                return TikTokPost(post_id, {}, refusal=REFUSED_LOGIN)
            logger.info("tiktok web: post %s has neither images nor play URLs", post_id)
        return post

    async def _answer_challenge(self, page_url: str, browser: str, html: str) -> dict[str, Any] | None:
        """If html is the proof-of-work page, solve it and reload page_url."""
        # Up to a million hashes (~1 s): off the event loop.
        cookies = await asyncio.to_thread(solve_challenge, html)
        if cookies is None:
            return None
        logger.info("tiktok web: solved TikTok's challenge, reloading the page")
        resp = await self._get_page(page_url, browser, cookies=cookies)
        # The page's own script gives these a 1-second lifetime; don't keep them.
        for name in cookies:
            self._session.cookies.delete(name)
        if resp is None:
            return None
        scope = _universal_scope(resp.text)
        if scope is None:
            logger.info("tiktok web: still no post data after the challenge (HTTP %s)", resp.status_code)
        return scope

    async def _get_page(self, url: str, browser: str, cookies: dict[str, str] | None = None) -> Any:
        try:
            return await self._session.get(
                url, impersonate=browser, headers=_junk_headers(), cookies=cookies,
                timeout=_PAGE_TIMEOUT,
            )
        except Exception as e:
            logger.info("tiktok web: page request failed (%s): %s", browser, e)
            return None

    async def download_first(
        self, urls: list[str], dest_stem: Path, *, image: bool
    ) -> tuple[Path, str] | None:
        """Stream the first of urls that answers with media to dest_stem + ext.

        Returns (path, url). Images go without a Referer so the URL that worked
        is one Telegram can fetch; videos send the Referer their CDN wants.
        """
        headers = None if image else {"Referer": _REFERER}
        for url in urls:
            path = await self._stream_to_file(url, dest_stem, headers=headers, image=image)
            if path is not None:
                return path, url
        return None

    async def _stream_to_file(
        self, url: str, dest_stem: Path, *, headers: dict[str, str] | None, image: bool
    ) -> Path | None:
        try:
            resp = await self._session.get(url, headers=headers, stream=True, timeout=_MEDIA_TIMEOUT)
        except Exception as e:
            logger.info("tiktok web: media request failed for %s: %s", url[:90], e)
            return None
        path: Path | None = None
        try:
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if image:
                ext = _IMAGE_EXTS.get(ctype)
            else:
                ext = None if ctype.startswith(("text/", "application/json")) else ".mp4"
            if resp.status_code != 200 or ext is None:
                logger.info("tiktok web: media HTTP %s (%s) for %s", resp.status_code, ctype, url[:90])
                return None
            path = dest_stem.with_name(dest_stem.name + ext)
            with open(path, "wb") as f:
                async for chunk in resp.aiter_content():
                    f.write(chunk)
        except Exception as e:
            logger.info("tiktok web: media download failed for %s: %s", url[:90], e)
            if path is not None:
                path.unlink(missing_ok=True)
            return None
        finally:
            await resp.aclose()
        if path.stat().st_size == 0:
            path.unlink(missing_ok=True)
            return None
        return path


_client: TikTokWebClient | None = None


def get_client() -> TikTokWebClient:
    global _client
    if _client is None:
        _client = TikTokWebClient()
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None


@dataclass
class WebResult:
    paths: list[Path] = field(default_factory=list)
    title: str | None = None
    author: str | None = None  # the poster's username, without the "@"
    # Downloaded path → the public URL it came from (photos only; video URLs
    # need this session's cookies, so Telegram couldn't fetch them).
    sources: dict[Path, str] = field(default_factory=dict)
    post_id: str | None = None
    photo_post: bool = False
    refusal: str | None = None


async def download_post(url: str, out_dir: Path, out_stem: str) -> WebResult:
    """Download a TikTok post's media from its web page.

    Photo posts give every slide at full resolution as <out_stem>_<n>.jpg;
    videos give <out_stem>_1.mp4. An empty result carries photo_post (so the
    caller can skip video-only fallbacks) and refusal when TikTok said no.
    """
    ref = parse_post_url(url)
    if ref is None:
        logger.info("tiktok web: no post id in %s", url)
        return WebResult()
    client = get_client()
    post = await client.fetch_post(ref)
    if post is None:
        return WebResult(post_id=ref.post_id, photo_post=ref.photo_link)
    if post.refusal:
        return WebResult(post_id=ref.post_id, photo_post=ref.photo_link, refusal=post.refusal)

    if post.is_photo_post:
        url_lists = post.image_url_lists()
        # A slideshow can hold dozens of slides; four at a time keeps it quick
        # without hammering the CDN. gather keeps the slides in post order.
        sem = asyncio.Semaphore(4)

        async def fetch(idx: int, urls: list[str]) -> tuple[Path, str] | None:
            async with sem:
                return await client.download_first(urls, out_dir / f"{out_stem}_{idx}", image=True)

        got = await asyncio.gather(*(fetch(i, u) for i, u in enumerate(url_lists, 1)))
        done = [g for g in got if g]
        if len(done) < len(url_lists):
            logger.warning("tiktok web: only %d of %d slides downloaded", len(done), len(url_lists))
        logger.info("tiktok web: photo post %s, %d slide(s)", ref.post_id, len(done))
        return WebResult(
            paths=[p for p, _ in done],
            title=post.title if done else None,
            author=post.author,
            sources={p: u for p, u in done},
            post_id=ref.post_id,
            photo_post=True,
        )

    got = await client.download_first(post.video_urls(), out_dir / f"{out_stem}_1", image=False)
    if not got:
        logger.info("tiktok web: no play URL of post %s downloaded", ref.post_id)
        return WebResult(post_id=ref.post_id)
    logger.info("tiktok web: video %s downloaded", ref.post_id)
    return WebResult(paths=[got[0]], title=post.title, author=post.author, post_id=ref.post_id)
