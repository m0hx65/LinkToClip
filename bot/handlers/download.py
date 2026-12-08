from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from aiogram import F, Router
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    FSInputFile,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    ReplyParameters,
)

from services import file_cache
from services.compressor import compress_video, split_video
from services.downloader import DownloadError, download_media, get_direct_urls
from services.file_cache import CachedItem, CachedMedia
from services.mtproto_sender import send_large_video
from utils.captions import build_caption
from utils.config import Settings
from utils.messaging import edit_or_replace_status
from utils.urltools import canonical_media_key, normalize_http_url

logger = logging.getLogger(__name__)

# Captions are HTML (utils.captions builds them) so the poster's name can link
# to their profile. Set on every send that carries one, cached replays too.
_CAPTION_MODE = ParseMode.HTML

router = Router(name="download")
_DOWNLOAD_SEMAPHORES: dict[int, asyncio.Semaphore] = {}


def _get_download_semaphore(limit: int) -> asyncio.Semaphore:
    sem = _DOWNLOAD_SEMAPHORES.get(limit)
    if sem is None:
        sem = asyncio.Semaphore(limit)
        _DOWNLOAD_SEMAPHORES[limit] = sem
    return sem


_URL_RE = re.compile(
    r"https?://[^\s<>\"]+|www\.[^\s<>\"]+",
    re.I,
)
_BARE_HOST = re.compile(
    r"\b(?:instagram|tiktok|twitter|x|youtube)\.com/[^\s<>\"]+|\byoutu\.be/[^\s<>\"]+",
    re.I,
)


_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


def _is_image(path: Path) -> bool:
    return path.suffix.lower() in _IMAGE_EXTS


# Handing Telegram a URL makes *its* servers fetch the media, so the file never
# leaves this host a second time. Hosts bill outbound traffic (Render: 5 GB free,
# then $0.15/GB), and a relay bot's egress is otherwise equal to everything it
# sends — so this is the difference between paying per reel and paying nothing.
# The Bot API caps URL sends at 5 MB for photos and 20 MB for everything else;
# anything larger still has to be uploaded from disk.
_URL_SEND_MAX_PHOTO = 5 * 1024 * 1024
_URL_SEND_MAX_VIDEO = 20 * 1024 * 1024


def _sendable_url(path: Path, sources: dict[Path, str], *, is_photo: bool) -> str | None:
    """The public URL Telegram can fetch instead of us uploading `path`.

    None when the file has no public source (yt-dlp results, compressed or
    split files) or is over the Bot API's URL-send limit. Every rejection is
    logged: the whole point of this path is bandwidth, so "we uploaded it"
    must never be silent — otherwise the logs can't tell a working URL send
    from a fallback that never tried.
    """
    url = sources.get(path)
    if not url:
        logger.info("Uploading %s: no public source URL for it", path.name)
        return None
    try:
        size = path.stat().st_size
    except OSError:
        return None
    limit = _URL_SEND_MAX_PHOTO if is_photo else _URL_SEND_MAX_VIDEO
    if size > limit:
        logger.info(
            "Uploading %s: %.1f MB exceeds the %d MB URL-send cap",
            path.name, size / (1024 * 1024), limit // (1024 * 1024),
        )
        return None
    return url


# Telegram messages can carry many links; cap the work per message so one
# paste can't monopolize the bot for everyone else.
_MAX_LINKS_PER_MESSAGE = 10


def _extract_urls(text: str) -> list[str]:
    """All downloadable URLs in the message, de-duplicated, in message order."""
    text = text.strip()
    found: list[tuple[int, str]] = []
    spans: list[tuple[int, int]] = []
    for m in _URL_RE.finditer(text):
        found.append((m.start(), normalize_http_url(m.group(0).rstrip(").,]"))))
        spans.append(m.span())
    for m in _BARE_HOST.finditer(text):
        # Skip bare-host matches that are part of a full URL already captured.
        if any(s <= m.start() < e for s, e in spans):
            continue
        found.append((m.start(), normalize_http_url("https://" + m.group(0).rstrip(").,]"))))
    found.sort(key=lambda t: t[0])
    return list(dict.fromkeys(u for _, u in found))


async def _safe_unlink(path: Path | None) -> None:
    if not path:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        logger.warning("Could not delete %s: %s", path, e)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Send a link from <b>Instagram</b> (reel/post/carousel/story/highlight), <b>TikTok</b> "
        "(video/photo post), <b>X/Twitter</b>, or <b>YouTube</b>.\n"
        "I'll download and send the video or photos here."
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await cmd_start(message)


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(
    message: Message,
    settings: Settings,
) -> None:
    urls = _extract_urls(message.text or "")
    if not urls:
        return

    note: str | None = None
    if len(urls) > _MAX_LINKS_PER_MESSAGE:
        note = (
            f"Note: only the first {_MAX_LINKS_PER_MESSAGE} links per message are "
            f"processed ({len(urls) - _MAX_LINKS_PER_MESSAGE} skipped)."
        )
        urls = urls[:_MAX_LINKS_PER_MESSAGE]

    await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
    status = await message.reply("Downloading...")
    semaphore = _get_download_semaphore(settings.max_concurrent_downloads)

    failures: list[str] = []
    for idx, url in enumerate(urls, 1):
        if len(urls) > 1:
            await edit_or_replace_status(status, f"Downloading link {idx}/{len(urls)}...")
        error = await _download_and_send(message, status, url, settings, semaphore)
        if error:
            failures.append(error if len(urls) == 1 else f"Link {idx}: {error}")

    lines = failures + ([note] if note else [])
    if lines:
        await edit_or_replace_status(status, "\n\n".join(lines))
    else:
        try:
            await status.delete()
        except Exception:
            logger.debug("Could not delete status message", exc_info=True)


# Only TelegramBadRequest means "I did not send this" — it is what Telegram
# returns when it can't fetch a URL ("failed to get HTTP URL content", "wrong
# file identifier/HTTP URL specified"). Timeouts and network errors are
# deliberately NOT caught: TelegramNetworkError subclasses TelegramAPIError,
# and a timed-out request may well have been delivered, so falling back to an
# upload there could post the same video twice. Those propagate to the
# caller's handler exactly as an upload failure always has.
def _reply_to(message: Message) -> ReplyParameters:
    """Attach results to the message that carried the link.

    allow_sending_without_reply keeps the media coming even if that message
    is gone by the time the download finishes — deleting the link mid-download
    should not cost the user the video.
    """
    return ReplyParameters(
        message_id=message.message_id,
        allow_sending_without_reply=True,
    )


def _remember(sent: list[CachedItem], posted: Message | list[Message] | None) -> None:
    """Collect the file_ids Telegram assigned, so a repeat can reuse them."""
    # A media group returns a list, every other send returns one message.
    posted_list = posted if isinstance(posted, list) else ([posted] if posted else [])
    for m in posted_list:
        if m.video:
            sent.append(CachedItem(kind="video", file_id=m.video.file_id))
        elif m.photo:
            sent.append(CachedItem(kind="photo", file_id=m.photo[-1].file_id))
        elif m.document:
            sent.append(CachedItem(kind="document", file_id=m.document.file_id))


def _cached_media(item: CachedItem, caption: str | None) -> InputMediaPhoto | InputMediaVideo | InputMediaDocument:
    if item.kind == "video":
        return InputMediaVideo(media=item.file_id, caption=caption, parse_mode=_CAPTION_MODE)
    if item.kind == "document":
        return InputMediaDocument(media=item.file_id, caption=caption, parse_mode=_CAPTION_MODE)
    return InputMediaPhoto(media=item.file_id, caption=caption, parse_mode=_CAPTION_MODE)


async def _send_cached_group(message: Message, items: list[CachedItem], caption: str | None) -> None:
    if len(items) > 1:
        # Same caption placement as the first send: under a photo/video album,
        # or on the last file of a file album (a file's caption sits under it).
        at = len(items) - 1 if items[0].kind == "document" else 0
        await message.answer_media_group(
            [_cached_media(item, caption if j == at else None) for j, item in enumerate(items)],
            reply_parameters=_reply_to(message),
        )
        return
    item = items[0]
    if item.kind == "video":
        await message.answer_video(
            item.file_id, caption=caption, supports_streaming=True,
            parse_mode=_CAPTION_MODE, reply_parameters=_reply_to(message),
        )
    elif item.kind == "document":
        await message.answer_document(
            item.file_id, caption=caption, parse_mode=_CAPTION_MODE, reply_parameters=_reply_to(message),
        )
    else:
        await message.answer_photo(
            item.file_id, caption=caption, parse_mode=_CAPTION_MODE, reply_parameters=_reply_to(message),
        )


async def _send_cached(message: Message, cached: CachedMedia) -> bool:
    """Resend media Telegram already holds. No download, no upload, no size cap.

    An album holds at most 10 items and can't mix files with photos/videos, so
    this replays the way the media first went out: photos/videos in albums of
    up to 10, full-resolution files in albums of their own.
    """
    visual = [i for i in cached.items if i.kind != "document"]
    files = [i for i in cached.items if i.kind == "document"]
    groups = [g[n:n + 10] for g in (visual, files) for n in range(0, len(g), 10)]
    for idx, group in enumerate(groups):
        try:
            await _send_cached_group(message, group, cached.caption if idx == 0 else None)
        except TelegramBadRequest as e:
            if idx == 0:
                logger.info("Cached file_id rejected (%s) — falling back to a fresh download", e)
                return False
            # Part of the set is already in the chat; a fresh download would
            # post it twice, so stop with what was delivered.
            logger.warning("Cached replay stopped after %d of %d albums: %s", idx, len(groups), e)
            return True
    logger.info("Sent from cache: %d file(s), nothing downloaded or uploaded", len(cached.items))
    return True


async def _send_video_by_url(
    message: Message, url: str, caption: str | None
) -> Message | None:
    """Ask Telegram to fetch and post the video itself. None if it refused."""
    try:
        posted = await message.answer_video(
            url,
            caption=caption,
            supports_streaming=True,
            parse_mode=_CAPTION_MODE,
            reply_parameters=_reply_to(message),
        )
        logger.info("Sent by URL, no upload: %s", url[:100])
        return posted
    except TelegramBadRequest as e:
        logger.info("URL send refused (%s) for %s — uploading instead", e, url[:100])
        return None


async def _send_photo_by_url(
    message: Message, url: str, caption: str | None
) -> Message | None:
    try:
        posted = await message.answer_photo(
            url,
            caption=caption,
            parse_mode=_CAPTION_MODE,
            reply_parameters=_reply_to(message),
        )
        logger.info("Sent by URL, no upload: %s", url[:100])
        return posted
    except TelegramBadRequest as e:
        logger.info("URL send refused (%s) for %s — uploading instead", e, url[:100])
        return None


async def _send_album_by_url(
    message: Message, urls: list[str], caption: str | None
) -> list[Message] | None:
    try:
        posted = await message.answer_media_group(
            [
                InputMediaPhoto(
                    media=u,
                    caption=(caption if j == 0 else None),
                    parse_mode=_CAPTION_MODE,
                )
                for j, u in enumerate(urls)
            ],
            reply_parameters=_reply_to(message),
        )
        logger.info("Sent album by URL, no upload: %d photos", len(urls))
        return posted
    except TelegramBadRequest as e:
        logger.info("URL album send refused (%s) — uploading %d files", e, len(urls))
        return None


async def _download_and_send(
    message: Message,
    status: Message,
    url: str,
    settings: Settings,
    semaphore: asyncio.Semaphore,
) -> str | None:
    """Download one link and send its media to the chat.

    Returns None on success, or user-facing error text for the caller to
    report. Temp files are always cleaned up.
    """
    work_paths: list[Path] = []
    compressed_paths: list[Path] = []
    part_paths: list[Path] = []

    # A link we have already served needs no resolver call, no download and no
    # upload — Telegram still holds the file. Checked before the queue so a
    # repeat stays instant even while another download is running.
    cache_key = canonical_media_key(url)
    cached = file_cache.get(cache_key)
    if cached is not None:
        if await _send_cached(message, cached):
            return None
        file_cache.drop(cache_key)

    # file_ids worth remembering, and whether this link produced a set we can
    # replay wholesale. Split parts and MTProto uploads don't yield usable
    # Bot API file_ids, so those links stay uncached.
    sent_media: list[CachedItem] = []
    cacheable = True

    try:
        if semaphore.locked():
            await edit_or_replace_status(
                status,
                "Another download is in progress. Your request is queued now...",
            )

        async with semaphore:
            _MAX_RETRIES = 3
            result = None
            for _attempt in range(_MAX_RETRIES + 1):
                try:
                    result = await download_media(url, settings)
                    break
                except DownloadError as e:
                    if not e.retryable or _attempt >= _MAX_RETRIES:
                        raise
                    await edit_or_replace_status(
                        status,
                        f"Download failed, retrying... ({_attempt + 1}/{_MAX_RETRIES})",
                    )
                    await asyncio.sleep(3)

            work_paths = [p for p in result.paths if p and p.is_file()]
            if not work_paths and result.path and result.path.is_file():
                work_paths = [result.path]

            if not work_paths:
                direct_urls = await get_direct_urls(url, settings)
                lines = [
                    "Could not download the media file.",
                    "You can try opening this link in a browser:",
                ]
                for u in direct_urls[:3]:
                    lines.append(u)
                if not direct_urls:
                    lines.append("(No direct URL available.)")
                return "\n".join(lines)

            logger.info(
                "Download ok files=%s author=%s text=%.80r",
                len(work_paths), result.meta.author, result.meta.text,
            )

            photo_paths = [p for p in work_paths if _is_image(p)]
            video_paths = [p for p in work_paths if not _is_image(p)]
            # Photos with a full-resolution original (TikTok photo posts) go out
            # as files instead — Telegram re-encodes photos and caps them at 2560 px.
            file_paths = [p for p in photo_paths if p in result.original_files]
            photo_paths = [p for p in photo_paths if p not in result.original_files]

            # Compression and splitting are the CPU/RAM-heavy steps, so they
            # stay inside the semaphore. The Telegram uploads below run outside
            # it, letting the next queued download start while this one uploads.
            send_items: list[tuple[Path, str | None, bool]] = []
            for source_path in video_paths:
                size = source_path.stat().st_size

                # Files over the Bot API limit go out over MTProto untouched
                # (up to ~2 GB) when API_ID/API_HASH are configured, so no
                # compression or splitting is needed for them.
                can_mtproto = (
                    settings.mtproto_enabled and size <= settings.mtproto_max_file_bytes
                )

                if (
                    size > settings.telegram_max_file_bytes
                    and not can_mtproto
                    and settings.enable_compression
                ):
                    compressed_path = source_path.with_name(source_path.stem + "_compressed.mp4")
                    ok = await compress_video(
                        source_path,
                        compressed_path,
                        settings.compress_target_bytes,
                    )
                    if ok and compressed_path.is_file():
                        new_size = compressed_path.stat().st_size
                        if new_size < size:
                            source_path = compressed_path
                            size = new_size
                            compressed_paths.append(compressed_path)
                            logger.info("Compressed to %s bytes", size)

                if size <= settings.telegram_max_file_bytes:
                    send_items.append((source_path, None, False))
                elif can_mtproto:
                    send_items.append((source_path, None, True))
                else:
                    await edit_or_replace_status(
                        status,
                        f"File is {size // (1024*1024)} MB — splitting into parts...",
                    )
                    parts = await split_video(
                        source_path, source_path.parent, settings.telegram_max_file_bytes
                    )
                    if parts:
                        n = len(parts)
                        for i, p in enumerate(parts, 1):
                            send_items.append((p, f"Part {i}/{n}", False))
                        part_paths.extend(parts)
                        logger.info("Split into %d parts: %s", n, source_path.name)
                    else:
                        logger.warning("Split failed for %s", source_path)

        # Who posted it and what they wrote, on whichever message comes first.
        caption = build_caption(result.meta)
        caption_used = False
        sent_anything = False

        # --- Send photos (single or carousel groups of up to 10) ---
        if photo_paths:
            await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_PHOTO)
            for chunk_start in range(0, len(photo_paths), 10):
                chunk = photo_paths[chunk_start:chunk_start + 10]
                cap = (caption or None) if not caption_used else None
                urls = [
                    _sendable_url(p, result.source_urls, is_photo=True) for p in chunk
                ]
                if len(chunk) == 1:
                    posted = (
                        await _send_photo_by_url(message, urls[0], cap)
                        if urls[0] is not None
                        else None
                    )
                    if posted is None:
                        posted = await message.answer_photo(
                            FSInputFile(chunk[0]),
                            caption=cap,
                            parse_mode=_CAPTION_MODE,
                            reply_parameters=_reply_to(message),
                        )
                else:
                    # One send_media_group call is all-or-nothing, so retrying
                    # the whole album from disk cannot duplicate anything.
                    posted = (
                        await _send_album_by_url(message, urls, cap)
                        if all(urls)
                        else None
                    )
                    if posted is None:
                        media = [
                            InputMediaPhoto(
                                media=FSInputFile(p),
                                caption=(cap if j == 0 else None),
                                parse_mode=_CAPTION_MODE,
                            )
                            for j, p in enumerate(chunk)
                        ]
                        posted = await message.answer_media_group(
                            media, reply_parameters=_reply_to(message)
                        )
                _remember(sent_media, posted)
                caption_used = True
                sent_anything = True

        # --- Full-resolution photos as files (TikTok photo posts) ---
        # A file arrives byte for byte, where a photo would be re-encoded and
        # shrunk. Telegram only fetches PDF/ZIP/GIF documents by URL, so these
        # are always uploaded.
        if file_paths:
            await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_DOCUMENT)
            for chunk_start in range(0, len(file_paths), 10):
                chunk = file_paths[chunk_start:chunk_start + 10]
                cap = (caption or None) if not caption_used else None
                files = [FSInputFile(p, filename=result.original_files[p]) for p in chunk]
                if len(files) == 1:
                    posted = await message.answer_document(
                        files[0],
                        caption=cap,
                        parse_mode=_CAPTION_MODE,
                        disable_content_type_detection=True,
                        reply_parameters=_reply_to(message),
                    )
                else:
                    # A file's caption shows right under it, so the post's text
                    # goes on the last file — where an album caption would sit.
                    posted = await message.answer_media_group(
                        [
                            InputMediaDocument(
                                media=f,
                                caption=(cap if j == len(files) - 1 else None),
                                parse_mode=_CAPTION_MODE,
                                disable_content_type_detection=True,
                            )
                            for j, f in enumerate(files)
                        ],
                        reply_parameters=_reply_to(message),
                    )
                _remember(sent_media, posted)
                caption_used = True
                sent_anything = True
            logger.info("Uploaded %d full-resolution photo(s) as files", len(file_paths))

        # --- Send videos ---
        for send_path, part_label, via_mtproto in send_items:
            await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
            if not caption_used:
                cap = f"{caption}\n{part_label}" if (caption and part_label) else (caption or part_label or None)
                caption_used = True
            else:
                cap = part_label

            # Cheapest path first: let Telegram pull the file from its origin.
            # Compressed and split files are absent from source_urls, so they
            # skip straight to the upload below.
            url_candidate = _sendable_url(send_path, result.source_urls, is_photo=False)
            if url_candidate:
                posted = await _send_video_by_url(message, url_candidate, cap)
                if posted is not None:
                    _remember(sent_media, posted)
                    sent_anything = True
                    continue

            if via_mtproto:
                # Telethon uploads don't hand back a Bot API file_id, so this
                # link can't be replayed from cache later.
                cacheable = False
                ok = await send_large_video(
                    settings,
                    message.chat.id,
                    send_path,
                    cap,
                    status_update=lambda text: edit_or_replace_status(status, text),
                    reply_to=message.message_id,
                )
                if ok:
                    sent_anything = True
                    continue
                # MTProto upload failed — fall back to the old split-into-parts path.
                size_mb = send_path.stat().st_size // (1024 * 1024)
                await edit_or_replace_status(
                    status,
                    f"Large upload failed — splitting the {size_mb} MB file into parts...",
                )
                parts = await split_video(
                    send_path, send_path.parent, settings.telegram_max_file_bytes
                )
                if not parts:
                    logger.warning("Split failed for %s", send_path)
                    continue
                part_paths.extend(parts)
                cacheable = False  # parts of one video, not a replayable set
                n = len(parts)
                for i, p in enumerate(parts, 1):
                    label = f"Part {i}/{n}"
                    await message.answer_video(
                        FSInputFile(p),
                        caption=f"{cap}\n{label}" if (cap and i == 1) else label,
                        supports_streaming=True,
                        parse_mode=_CAPTION_MODE,
                        reply_parameters=_reply_to(message),
                    )
                    sent_anything = True
                continue

            posted = await message.answer_video(
                FSInputFile(send_path),
                caption=cap,
                supports_streaming=True,
                parse_mode=_CAPTION_MODE,
                reply_parameters=_reply_to(message),
            )
            _remember(sent_media, posted)
            sent_anything = True

        if sent_anything:
            if cacheable and sent_media:
                file_cache.put(cache_key, sent_media, caption or None)
            return None
        direct_urls = await get_direct_urls(url, settings)
        lines = ["Could not send the file (splitting failed). Download links:"]
        for u in direct_urls[:5]:
            lines.append(u)
        if not direct_urls:
            lines.append("No stable direct URL. Try downloading on a PC with yt-dlp.")
        return "\n".join(lines)

    except DownloadError as e:
        logger.warning("DownloadError: %s", e)
        return str(e)
    except Exception:
        logger.exception("Handler error")
        return "Something went wrong. Please try again later."
    finally:
        for p in [*part_paths, *compressed_paths, *work_paths]:
            await _safe_unlink(p)
