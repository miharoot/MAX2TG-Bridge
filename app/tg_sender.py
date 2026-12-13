import asyncio
import io
import logging

from telegram import (
    Bot,
    InputFile,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    ReplyParameters,
)
from telegram.constants import ParseMode, ReactionEmoji
from telegram.error import BadRequest, InvalidToken, NetworkError, RetryAfter, TimedOut
from telegram.request import HTTPXRequest

from app.topics import TopicStore

log = logging.getLogger(__name__)

# Reactions the bridge puts on Telegram messages: one confirming MAX
# accepted a reply sent from a topic, one mirroring "the other side read
# this" back from a MAX read marker. Both must come from Telegram's own
# fixed set (telegram.constants.ReactionEmoji) — a bot cannot invent one.
# ✅ stood in the read slot for a long time and never once worked: it is
# not in that set, python-telegram-bot therefore sent it as a custom-emoji
# id, and Telegram answered BadRequest ("custom_emoji_id must be a valid
# number") every time, invisibly, because the failure was logged at debug
# level.
DELIVERED_REACTION = "🕊"
READ_RECEIPT_REACTION = "👀"
# Shown for a MAX reaction Telegram has no way to show (its emoji is not in
# the set a bot may react with): something was reacted, without a guess at
# what. Neutral on purpose — a 👍 would claim approval nobody gave.
NEUTRAL_REACTION = "💊"
_ALLOWED_REACTIONS = frozenset(e.value for e in ReactionEmoji)


def telegram_reaction(emoji: str | None) -> str | None:
    """The emoji as Telegram lets a bot react with it, or None.

    MAX and Telegram spell some emoji differently — with or without the
    U+FE0F variation selector (❤️ against ❤) — so both spellings are tried.
    """
    if not emoji:
        return None
    for candidate in (emoji, emoji.replace("\ufe0f", ""), emoji + "\ufe0f"):
        if candidate in _ALLOWED_REACTIONS:
            return candidate
    return None


# How Telegram words "that forum topic no longer exists" — someone deleted
# it by hand in Telegram, while the bridge still has it on file.
_TOPIC_GONE_MARKERS = ("thread not found", "topic_deleted", "topic_id_invalid")


class TopicGone(BadRequest):
    """The forum topic a message was sent to has been deleted in Telegram.

    Raised instead of the usual "three attempts, then None": repeating
    cannot bring a topic back, and returning None made the caller believe
    the message was delivered — every message for that chat was then
    silently dropped for as long as the dead binding stayed on file.
    A BadRequest subclass, so callers that already tolerate a BadRequest
    keep doing so.
    """


def _is_topic_gone(exc: BaseException) -> bool:
    if not isinstance(exc, BadRequest):
        return False
    text = str(getattr(exc, "message", "") or exc).lower()
    return any(marker in text for marker in _TOPIC_GONE_MARKERS)


TG_MAX_LENGTH = 4096
TG_CAPTION_MAX = 1024
TG_TOPIC_NAME_MAX = 128
MAX_RETRIES = 3
TG_CONNECT_TIMEOUT = 20.0
TG_REQUEST_TIMEOUT = 180.0
# Wait between attempts to reach Telegram at startup: the first pause,
# then that much longer each time, up to the cap.
TG_START_RETRY_STEP = 10
TG_START_RETRY_MAX = 60


def _looks_numeric(title: str) -> bool:
    """A title is 'placeholder' when it carries no human-readable name yet."""
    title = (title or "").strip()
    return not title or title.isdigit() or title.startswith("DM:")


async def retry_until_reachable(what: str, action) -> None:
    """Run ``action()`` until Telegram answers, waiting out a dead network.

    The bridge goes through a SOCKS5 proxy, which on a reboot can easily
    come up after the container does. The very first call used to be an
    unguarded get_me(), so a proxy that wasn't there yet killed the whole
    process before a single line of work — the bridge must outlive its
    network instead. Attempts are 10s apart, then 20s, 30s… up to a
    minute — often enough that a proxy coming up is noticed quickly,
    rare enough that an outage doesn't fill the log. A bad token is not
    waited out: no amount of retrying fixes it.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            await action()
            if attempt > 1:
                log.info("Telegram reachable again (%s, attempt %d)", what, attempt)
            return
        except InvalidToken:
            raise
        except (NetworkError, TimedOut, OSError) as exc:
            delay = min(TG_START_RETRY_STEP * attempt, TG_START_RETRY_MAX)
            log.warning("Telegram unreachable during %s (attempt %d): %s — "
                        "retrying in %ds", what, attempt, exc, delay)
            await asyncio.sleep(delay)


class TelegramSender:
    def __init__(self, token: str, default_chat_id: str, topic_store: TopicStore,
                 proxy_url: str | None = None, chat_routes: dict[str, int] | None = None,
                 max_upload_bytes: int | None = None):
        request = HTTPXRequest(
            proxy=proxy_url,
            connect_timeout=TG_CONNECT_TIMEOUT,
            read_timeout=TG_REQUEST_TIMEOUT,
            write_timeout=TG_REQUEST_TIMEOUT,
            media_write_timeout=TG_REQUEST_TIMEOUT,
            pool_timeout=TG_CONNECT_TIMEOUT,
        )
        self._bot = Bot(token=token, request=request)
        self._default_chat_id = str(default_chat_id)
        self._topics = topic_store
        self._chat_routes = {str(k): int(v) for k, v in (chat_routes or {}).items()}
        self._topic_lock = asyncio.Lock()
        # Ceiling for anything uploaded *to* Telegram (TG_UPLOAD_MB). The
        # Bot API refuses files past its own limit, and a MAX chat can
        # legitimately carry something bigger than Telegram will take —
        # MAX_DOWNLOAD_MB governs what we pull from MAX, which is a
        # different question. None disables the check.
        self._max_upload_bytes = max_upload_bytes or None

    @property
    def bot(self) -> Bot:
        return self._bot

    @property
    def chat_id(self) -> str:
        """Default/fallback Telegram chat — used for bot-status messages and
        as the target for Max chats that have no explicit route yet."""
        return self._default_chat_id

    @property
    def topic_store(self) -> TopicStore:
        return self._topics

    async def start(self):
        """Connect, waiting out a network that isn't there yet.

        app/main.py drives this in the background (see _bring_up_telegram)
        so the MAX side doesn't wait on Telegram; ``connect`` is the single
        attempt it retries.
        """
        await retry_until_reachable("bot startup", self.connect)

    async def connect(self) -> None:
        await self._bot.initialize()
        me = await self._bot.get_me()
        log.info("Telegram bot ready: @%s", me.username)

    async def stop(self):
        await self._bot.shutdown()

    # ── routing ─────────────────────────────────────────────────────

    def resolve_chat_id(self, max_chat_id) -> str:
        """Which Telegram supergroup a given Max chat should be forwarded to.

        Priority: (1) an existing topic binding (TopicStore) — this is the
        source of truth once a topic exists, since /bind may have created it
        in a non-default group; (2) a static MAX_CHAT_ROUTES entry, for
        chats that should land in a specific group the very first time a
        message arrives; (3) the configured default group.
        """
        bound = self._topics.get_chat_id(max_chat_id)
        if bound is not None:
            return str(bound)
        routed = self._chat_routes.get(str(max_chat_id))
        if routed is not None:
            return str(routed)
        return self._default_chat_id

    def all_known_chat_ids(self) -> set[int]:
        """Every distinct Telegram supergroup the bridge currently knows
        about: groups with at least one bound topic, groups pre-configured
        via MAX_CHAT_ROUTES, and the default group."""
        ids = set(self._topics.all_tg_chat_ids())
        ids.update(self._chat_routes.values())
        ids.add(int(self._default_chat_id))
        return ids

    async def broadcast(self, text: str) -> None:
        """Send a status message (General topic) to every Telegram group
        the bridge is routing to — not just the default one. Used for
        bot-wide notices like MAX connection loss/recovery, since with
        multi-group routing a person watching only a non-default group
        would otherwise never see them."""
        for chat_id in self.all_known_chat_ids():
            await self.send(text, chat_id=chat_id)

    async def set_reaction(self, chat_id: str | int, message_id: int, emoji: str) -> bool:
        """Best-effort: put a single emoji reaction on a Telegram message.

        Used to mirror a MAX "read" event onto the last message we
        forwarded into that chat's topic — matching the existing pattern
        where a Telegram→MAX reply gets a delivery reaction once MAX confirms
        delivery. Returns False on any failure — e.g. the message is too
        old for Telegram to accept a reaction on, or the bot lacks
        permission — since a missed reaction shouldn't be treated as a
        hard error. The failure is logged at warning level: at debug it
        was invisible in the normal log, so a reaction Telegram refused
        looked exactly like a read marker that never arrived.

        Goes through the same ``_retry`` as every other Telegram call. It
        used to hit the API once: a single connect timeout on the proxy —
        the ordinary way this bridge's network misbehaves — dropped the
        reaction for good, and MAX never repeats a read marker.
        """
        if emoji not in _ALLOWED_REACTIONS:
            # Telegram takes only its own fixed set from a bot;
            # python-telegram-bot quietly turns anything else into a
            # custom-emoji id and the API rejects it. Said plainly here,
            # because as a BadRequest it read like a network problem.
            log.error(
                "Telegram does not accept %r as a reaction from a bot — it is "
                "not in telegram.constants.ReactionEmoji, so the reaction on "
                "message %s in %s was not attempted",
                emoji, message_id, chat_id,
            )
            return False
        try:
            result = await self._retry(
                lambda: self._bot.set_message_reaction(
                    chat_id=chat_id, message_id=message_id, reaction=emoji,
                ),
                permanent=(BadRequest,),
            )
        except BadRequest as exc:
            # The message is too old, deleted, or the chat forbids this
            # reaction — repeating changes none of that.
            log.warning("Telegram refused reaction %r on message %s in %s: %s",
                        emoji, message_id, chat_id, exc)
            return False
        if result is None:
            log.warning("Could not set reaction %r on message %s in %s",
                        emoji, message_id, chat_id)
            return False
        return bool(result)

    async def edit_text_or_caption(self, chat_id: str | int, message_id: int,
                                   text: str) -> bool:
        """Replace the text of one of the bot's own messages (HTML).

        A forwarded MAX message is either a text message or media with a
        caption, and which one isn't on record — so the text is tried
        first and the caption when Telegram says there is no text.
        """
        try:
            await self._retry(
                lambda: self._bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id,
                    text=text[:TG_MAX_LENGTH], parse_mode=ParseMode.HTML),
                permanent=(BadRequest,),
            )
            return True
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return True
            if "no text in the message" not in str(exc).lower():
                log.warning("Telegram refused editing message %s in %s: %s",
                            message_id, chat_id, exc)
                return False
        try:
            await self._retry(
                lambda: self._bot.edit_message_caption(
                    chat_id=chat_id, message_id=message_id,
                    caption=self._truncate_caption(text), parse_mode=ParseMode.HTML),
                permanent=(BadRequest,),
            )
            return True
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return True
            log.warning("Telegram refused editing the caption of message %s in %s: %s",
                        message_id, chat_id, exc)
            return False

    async def clear_reaction(self, chat_id: str | int, message_id: int) -> bool:
        """Take the bot's reaction off a Telegram message (best-effort)."""
        try:
            result = await self._retry(
                lambda: self._bot.set_message_reaction(
                    chat_id=chat_id, message_id=message_id, reaction=[],
                ),
                permanent=(BadRequest,),
            )
        except BadRequest as exc:
            log.warning("Telegram refused clearing the reaction on message %s in %s: %s",
                        message_id, chat_id, exc)
            return False
        return bool(result)

    # ── forum topics ───────────────────────────────────────────────

    async def ensure_topic(self, max_chat_id, title: str, *, force_rename: bool = False) -> int | None:
        """Return the Telegram forum topic (thread) ID for a Max chat.

        Creates the topic (in the resolved target group — see
        ``resolve_chat_id``) on first use. If a previously created topic
        carries a different name, it's renamed when either the stored title
        looks like a placeholder (numeric ID or a "DM:" fallback) and the
        new one doesn't, or when ``force_rename=True`` — used by the caller
        once it has *confirmed* (via a live MAX lookup, not just a guess)
        what the chat is actually called, e.g. a group chat resolved after
        being created at runtime. Returns None if topic creation fails —
        callers then fall back to the General topic.
        """
        title = (title or str(max_chat_id)).strip()[:TG_TOPIC_NAME_MAX]
        target_chat_id = self.resolve_chat_id(max_chat_id)

        existing = self._topics.get_topic(max_chat_id)
        if existing is not None:
            stored = self._topics.get_title(max_chat_id) or ""
            should_rename = bool(title) and title != stored and (
                force_rename or (_looks_numeric(stored) and not _looks_numeric(title))
            )
            if should_rename:
                try:
                    await self._bot.edit_forum_topic(
                        chat_id=target_chat_id, message_thread_id=existing, name=title
                    )
                    self._topics.update_title(max_chat_id, title)
                    log.info("Renamed forum topic %s → %r", existing, title)
                except Exception:
                    log.exception("Failed to rename forum topic %s", existing)
            return existing

        async with self._topic_lock:
            existing = self._topics.get_topic(max_chat_id)
            if existing is not None:
                return existing
            try:
                topic = await self._bot.create_forum_topic(
                    chat_id=target_chat_id, name=title
                )
            except Exception:
                log.exception(
                    "Failed to create forum topic for Max chat %s in %s — is the "
                    "supergroup a forum and is the bot an admin with 'Manage Topics'?",
                    max_chat_id, target_chat_id,
                )
                return None
            thread_id = topic.message_thread_id
            self._topics.set_topic(max_chat_id, int(target_chat_id), thread_id, title)
            log.info("Created forum topic %r (chat=%s thread=%s) for Max chat %s",
                     title, target_chat_id, thread_id, max_chat_id)
            return thread_id

    async def recreate_topic(self, max_chat_id, dead_thread_id: int) -> tuple[int | None, bool]:
        """Replace a forum topic that was deleted in Telegram.

        The new topic goes into the same group under the same title as the
        dead one — dropping the binding and letting ensure_topic start over
        would have moved a chat bound with /bind into another group back to
        the default one. Returns ``(thread_id, created)``: ``created`` is
        False when another delivery already replaced it (two messages for
        the same chat can hit the dead topic at once), and thread_id is
        None if Telegram refused to create one.
        """
        async with self._topic_lock:
            current = self._topics.get_topic(max_chat_id)
            if current is not None and current != dead_thread_id:
                return current, False
            target_chat_id = self._topics.get_chat_id(max_chat_id)
            if target_chat_id is None:
                target_chat_id = self.resolve_chat_id(max_chat_id)
            title = (self._topics.get_title(max_chat_id) or str(max_chat_id))[:TG_TOPIC_NAME_MAX]
            try:
                topic = await self._bot.create_forum_topic(chat_id=target_chat_id, name=title)
            except Exception:
                log.exception("Failed to recreate the deleted forum topic for Max chat %s in %s",
                              max_chat_id, target_chat_id)
                return None, False
            thread_id = topic.message_thread_id
            self._topics.set_topic(max_chat_id, int(target_chat_id), thread_id, title)
            log.warning("Forum topic %s for Max chat %s was deleted in Telegram — "
                        "recreated it as %r (chat=%s thread=%s)",
                        dead_thread_id, max_chat_id, title, target_chat_id, thread_id)
            return thread_id, True

    # ── helpers ────────────────────────────────────────────────────

    def _truncate_caption(self, text: str) -> str:
        if len(text) > TG_CAPTION_MAX:
            return text[: TG_CAPTION_MAX - 20] + "\n\n[...усечено]"
        return text

    def _too_large(self, data: bytes, what: str) -> bool:
        """True if Telegram would reject this upload for its size.

        Refusing here, before the request, turns a doomed Bot API call
        into a caller-visible ``None`` — every send_* caller in
        app/max_listener.py already treats that as "couldn't send" and
        posts a text fallback naming the attachment, so an oversized file
        is announced in the topic instead of vanishing."""
        if self._max_upload_bytes and len(data) > self._max_upload_bytes:
            log.warning(
                "Not uploading %s to Telegram: %d bytes exceeds the "
                "TG_UPLOAD_MB limit of %d bytes",
                what, len(data), self._max_upload_bytes,
            )
            return True
        return False

    async def _retry(self, coro_factory, permanent: tuple = ()):
        """``permanent`` names errors that repeating cannot fix — they are
        re-raised for the caller instead of costing three attempts and
        three stack traces. Empty by default, so every existing caller
        keeps retrying exactly as before."""
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return await coro_factory()
            except permanent:
                raise
            except RetryAfter as e:
                log.warning("Telegram rate limit, retry after %ss", e.retry_after)
                await asyncio.sleep(e.retry_after)
            except TimedOut:
                log.warning("Telegram timeout (attempt %d/%d)", attempt, MAX_RETRIES)
                await asyncio.sleep(2 * attempt)
            except Exception as exc:
                if _is_topic_gone(exc):
                    raise TopicGone(str(exc)) from exc
                log.exception("Failed to send to Telegram (attempt %d/%d)", attempt, MAX_RETRIES)
                if attempt == MAX_RETRIES:
                    return None
                await asyncio.sleep(2 * attempt)
        return None

    # ── send methods ───────────────────────────────────────────────
    # Every send_* method accepts an explicit ``chat_id``; callers that don't
    # care about routing (e.g. bot-status notifications) can omit it and it
    # falls back to the configured default group.

    async def send(self, text: str, message_thread_id: int | None = None,
                    chat_id: str | int | None = None,
                    reply_to_message_id: int | None = None):
        if not text:
            return None

        if len(text) > TG_MAX_LENGTH:
            text = text[: TG_MAX_LENGTH - 20] + "\n\n[...усечено]"

        extra = {}
        if reply_to_message_id is not None:
            # A reply whose original was deleted in Telegram still goes out,
            # just without the quote.
            extra["reply_parameters"] = ReplyParameters(
                message_id=int(reply_to_message_id), allow_sending_without_reply=True)
        return await self._retry(
            lambda: self._bot.send_message(
                chat_id=chat_id if chat_id is not None else self._default_chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                message_thread_id=message_thread_id,
                **extra,
            )
        )

    async def send_photo(self, data: bytes, caption: str = "", filename: str = "photo.jpg",
                         message_thread_id: int | None = None,
                         chat_id: str | int | None = None):
        if self._too_large(data, f"photo {filename!r}"):
            return None
        caption = self._truncate_caption(caption)
        return await self._retry(
            lambda: self._bot.send_photo(
                chat_id=chat_id if chat_id is not None else self._default_chat_id,
                photo=InputFile(io.BytesIO(data), filename=filename),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                message_thread_id=message_thread_id,
            )
        )

    async def send_document(self, data: bytes, caption: str = "", filename: str = "file",
                            message_thread_id: int | None = None,
                            chat_id: str | int | None = None):
        if self._too_large(data, f"document {filename!r}"):
            return None
        caption = self._truncate_caption(caption)
        return await self._retry(
            lambda: self._bot.send_document(
                chat_id=chat_id if chat_id is not None else self._default_chat_id,
                document=InputFile(io.BytesIO(data), filename=filename),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                message_thread_id=message_thread_id,
            )
        )

    async def send_video(self, data: bytes, caption: str = "", filename: str = "video.mp4",
                         message_thread_id: int | None = None,
                         chat_id: str | int | None = None):
        if self._too_large(data, f"video {filename!r}"):
            return None
        caption = self._truncate_caption(caption)
        return await self._retry(
            lambda: self._bot.send_video(
                chat_id=chat_id if chat_id is not None else self._default_chat_id,
                video=InputFile(io.BytesIO(data), filename=filename),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                message_thread_id=message_thread_id,
            )
        )

    async def send_animation(self, data: bytes, caption: str = "",
                             filename: str = "animation.gif",
                             message_thread_id: int | None = None,
                             chat_id: str | int | None = None):
        if self._too_large(data, f"animation {filename!r}"):
            return None
        caption = self._truncate_caption(caption)
        return await self._retry(
            lambda: self._bot.send_animation(
                chat_id=chat_id if chat_id is not None else self._default_chat_id,
                animation=InputFile(io.BytesIO(data), filename=filename),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                message_thread_id=message_thread_id,
            )
        )

    async def send_voice(self, data: bytes, caption: str = "",
                         message_thread_id: int | None = None,
                         chat_id: str | int | None = None):
        if self._too_large(data, "voice message"):
            return None
        caption = self._truncate_caption(caption)
        target = chat_id if chat_id is not None else self._default_chat_id
        result = await self._retry(
            lambda: self._bot.send_voice(
                chat_id=target,
                voice=InputFile(io.BytesIO(data), filename="voice.ogg"),
                caption=caption or None,
                parse_mode=ParseMode.HTML,
                message_thread_id=message_thread_id,
            )
        )
        if result is None:
            log.info("send_voice failed, falling back to send_audio")
            result = await self._retry(
                lambda: self._bot.send_audio(
                    chat_id=target,
                    audio=InputFile(io.BytesIO(data), filename="audio.m4a"),
                    caption=caption or None,
                    parse_mode=ParseMode.HTML,
                    message_thread_id=message_thread_id,
                )
            )
        return result

    async def send_sticker(self, data: bytes, message_thread_id: int | None = None,
                           chat_id: str | int | None = None):
        if self._too_large(data, "sticker"):
            return None
        return await self._retry(
            lambda: self._bot.send_sticker(
                chat_id=chat_id if chat_id is not None else self._default_chat_id,
                sticker=InputFile(io.BytesIO(data), filename="sticker.webp"),
                message_thread_id=message_thread_id,
            )
        )

    async def send_media_group(
        self,
        items: list[tuple[str, bytes, str]],
        caption: str = "",
        message_thread_id: int | None = None,
        chat_id: str | int | None = None,
    ):
        """Send photos/videos or documents as Telegram albums, max 10 per
        group. Returns the last sent Message (so callers can track it for
        read-receipt mirroring, same as plain text sends), or None if every
        chunk failed to send."""
        caption = self._truncate_caption(caption)
        target = chat_id if chat_id is not None else self._default_chat_id
        last_message = None
        items = [item for item in items
                 if not self._too_large(item[1], f"album item {item[2]!r}")]
        for offset in range(0, len(items), 10):
            chunk = items[offset:offset + 10]

            def build_media():
                media = []
                for index, (kind, data, filename) in enumerate(chunk):
                    kwargs = {
                        "media": InputFile(data, filename=filename, attach=True),
                        "caption": caption if index == 0 else None,
                        "parse_mode": ParseMode.HTML if index == 0 else None,
                    }
                    if kind == "photo":
                        media.append(InputMediaPhoto(**kwargs))
                    elif kind == "video":
                        media.append(InputMediaVideo(**kwargs))
                    else:
                        media.append(InputMediaDocument(**kwargs))
                return media

            result = await self._retry(
                lambda: self._bot.send_media_group(
                    chat_id=target,
                    media=build_media(),
                    message_thread_id=message_thread_id,
                )
            )
            if result:
                last_message = result[-1]
        return last_message
