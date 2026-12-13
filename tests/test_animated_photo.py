from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.max_listener import _send_attach, _try_send_media_group
from app.pymax_client import MaxMessage, _attachment_to_dict
from app.tg_sender import TelegramSender
from app.topics import TopicStore


MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(16)
GIF = b"GIF89a" + bytes(16)
POSTER = "https://i.oneme.ru/poster.jpg"
ANIMATION = "https://v2.oneme.ru/animation.mp4"


def make_sender():
    return SimpleNamespace(
        send_animation=AsyncMock(return_value=MagicMock(message_id=7)),
        send_photo=AsyncMock(return_value=MagicMock(message_id=8)),
        send=AsyncMock(return_value=MagicMock(message_id=9)),
        send_media_group=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_pymax_photo_preserves_playable_animation():
    from pymax.types.domain.attachments import PhotoAttachment

    wire = _attachment_to_dict(PhotoAttachment.model_validate({
        "_type": "PHOTO", "photoId": 12, "photoToken": "synthetic",
        "width": 256, "height": 256, "baseUrl": POSTER,
        "gif": True, "mp4Url": ANIMATION,
    }))
    assert wire["gif"] is True
    assert wire["mp4Url"] == ANIMATION
    client = SimpleNamespace(download_file=AsyncMock(return_value=MP4))
    sender = make_sender()

    result = await _send_attach(wire, client, sender, "caption", 42, chat_id=-100123)

    assert result is sender.send_animation.return_value
    client.download_file.assert_awaited_once_with(ANIMATION)
    sender.send_animation.assert_awaited_once_with(
        MP4, caption="caption", filename="animation.mp4",
        message_thread_id=42, chat_id=-100123,
    )
    sender.send_photo.assert_not_awaited()
    sender.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_uses_original_gif_if_mp4_is_unavailable():
    client = SimpleNamespace(download_file=AsyncMock(side_effect=[None, GIF]))
    sender = make_sender()
    await _send_attach(
        {"_type": "PHOTO", "gif": True, "mp4_url": ANIMATION, "baseUrl": POSTER},
        client, sender, "caption",
    )
    sender.send_animation.assert_awaited_once_with(
        GIF, caption="caption", filename="animation.gif",
        message_thread_id=None, chat_id=None,
    )
    sender.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_still_preview_is_not_forwarded_as_animation():
    client = SimpleNamespace(download_file=AsyncMock(return_value=b"\xff\xd8\xffposter"))
    sender = make_sender()
    result = await _send_attach(
        {"_type": "PHOTO", "gif": True, "baseUrl": POSTER},
        client, sender, "caption", 42,
    )
    assert result is sender.send.return_value
    sender.send.assert_awaited_once_with(
        "caption\n<i>[анимация — не удалось загрузить]</i>",
        message_thread_id=42, chat_id=None,
    )
    sender.send_photo.assert_not_awaited()
    sender.send_animation.assert_not_awaited()


@pytest.mark.asyncio
async def test_animation_send_failure_does_not_send_second_media():
    client = SimpleNamespace(download_file=AsyncMock(return_value=MP4))
    sender = make_sender()
    sender.send_animation.return_value = None
    await _send_attach(
        {"_type": "PHOTO", "mp4Url": ANIMATION, "baseUrl": POSTER},
        client, sender, "caption",
    )
    client.download_file.assert_awaited_once_with(ANIMATION)
    sender.send_animation.assert_awaited_once()
    sender.send_photo.assert_not_awaited()
    sender.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_animation_is_not_flattened_into_an_album():
    client = SimpleNamespace(download_file=AsyncMock())
    sender = make_sender()
    msg = MaxMessage(chat_id=-10, message_id="77")
    result = await _try_send_media_group(
        [{"_type": "PHOTO", "baseUrl": POSTER},
         {"_type": "PHOTO", "gif": True, "mp4Url": ANIMATION}],
        client, sender, "caption", 42, msg,
    )
    assert result is None
    client.download_file.assert_not_awaited()
    sender.send_media_group.assert_not_awaited()


@pytest.mark.asyncio
async def test_static_photo_still_uses_photo_sender():
    client = SimpleNamespace(download_file=AsyncMock(return_value=b"photo"))
    sender = make_sender()
    result = await _send_attach(
        {"_type": "PHOTO", "baseUrl": POSTER},
        client, sender, "caption", 42,
    )
    assert result is sender.send_photo.return_value
    sender.send_photo.assert_awaited_once()
    sender.send_animation.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_sender_preserves_route_and_upload_limit(tmp_path):
    store = TopicStore(str(tmp_path / "topics.json"))
    with patch("app.tg_sender.Bot"):
        sender = TelegramSender("dummy-token", "-100999", store, max_upload_bytes=100)
    sender._bot = MagicMock()
    sender._bot.send_animation = AsyncMock(return_value=MagicMock(message_id=7))
    result = await sender.send_animation(
        GIF, caption="caption", message_thread_id=42, chat_id=-100123,
    )
    assert result is sender._bot.send_animation.return_value
    kwargs = sender._bot.send_animation.await_args.kwargs
    assert kwargs["chat_id"] == -100123
    assert kwargs["message_thread_id"] == 42
    assert kwargs["caption"] == "caption"
    assert kwargs["animation"].filename == "animation.gif"

    sender._bot.send_animation.reset_mock()
    assert await sender.send_animation(b"x" * 101) is None
    sender._bot.send_animation.assert_not_awaited()
