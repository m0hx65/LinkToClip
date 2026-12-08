"""The caption under every download: the account that posted it, then its text."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from urllib.parse import quote

from platforms import Platform

# Telegram's limit for a media caption, counted on the visible text.
CAPTION_LIMIT = 1024
# Room kept free for the "Part 1/3" line the first part of a split video gets.
_PART_LABEL_ROOM = len("\nPart 99/99")


@dataclass(frozen=True)
class PostMeta:
    """What a caption shows about a post."""

    text: str | None = None  # the post's caption / tweet text; a YouTube video's title
    author: str | None = None  # the account as shown: "@username", or a channel name
    author_url: str | None = None  # the account's profile page

    def or_else(self, other: PostMeta) -> PostMeta:
        """This, with whatever it lacks taken from `other`. The account and its
        link travel together, so a link never points at a different account."""
        author, url = (self.author, self.author_url) if self.author else (other.author, other.author_url)
        return PostMeta(text=self.text or other.text, author=author, author_url=url)


# Each platform's profile link and the usernames it allows. Anything else a
# source hands back as the "username" (a TikTok sec_uid, a numeric user id)
# isn't one. YouTube handles may use non-Latin letters, hence \w there.
_PROFILES: dict[Platform, tuple[str, re.Pattern[str]]] = {
    Platform.INSTAGRAM: ("https://www.instagram.com/{}/", re.compile(r"[A-Za-z0-9._]{1,30}")),
    Platform.TIKTOK: ("https://www.tiktok.com/@{}", re.compile(r"[A-Za-z0-9._]{1,30}")),
    Platform.TWITTER: ("https://x.com/{}", re.compile(r"[A-Za-z0-9_]{1,20}")),
    Platform.YOUTUBE: ("https://www.youtube.com/@{}", re.compile(r"[\w.-]{3,30}")),
}


def account(platform: Platform, username: str | None) -> PostMeta:
    """An account the way captions show it: "@username", linked to its
    profile. Empty when `username` isn't a valid username on `platform`."""
    name = (username or "").strip().lstrip("@")
    profile = _PROFILES.get(platform)
    if not name or profile is None or not profile[1].fullmatch(name):
        return PostMeta()
    return PostMeta(author=f"@{name}", author_url=profile[0].format(quote(name)))


def tg_len(text: str) -> int:
    """Length the way Telegram measures text: UTF-16 code units, so an emoji
    outside the Basic Multilingual Plane counts twice. Never undercounts."""
    return len(text.encode("utf-16-le")) // 2


def _clip(text: str, budget: int) -> str:
    """`text` cut to fit `budget` characters, ending in "…" when it was cut."""
    if tg_len(text) <= budget:
        return text
    kept: list[str] = []
    used = 0
    for ch in text:
        width = tg_len(ch)
        if used + width > budget - 1:  # keep one for the ellipsis
            break
        kept.append(ch)
        used += width
    return "".join(kept).rstrip() + "…" if budget > 0 else ""


def build_caption(meta: PostMeta) -> str:
    """HTML caption: "👤 @username" on top, linked to the account's profile,
    and the post's text under it. Either line is left out when unknown, so
    this is "" when nothing is known.

    The link matters: a bare "@name" in a Telegram message turns into a link
    to whichever *Telegram* user owns that name — rarely the poster.

    The visible text fits Telegram's caption limit with room left for a split
    video's part label; a long post text is cut and ends in "…".
    """
    text = (meta.text or "").strip()
    author = (meta.author or "").strip()
    budget = CAPTION_LIMIT - _PART_LABEL_ROOM
    lines: list[str] = []
    if author:
        shown = html.escape(author, quote=False)
        if meta.author_url:
            shown = f'<a href="{html.escape(meta.author_url)}">{shown}</a>'
        lines.append(f"👤 {shown}")
        budget -= tg_len(f"👤 {author}\n")
    if text:
        body = _clip(text, budget)
        if body:
            lines.append(html.escape(body, quote=False))
    return "\n".join(lines)
