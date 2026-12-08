from aiogram.types import Message

_TYPE_LABELS = {
    "text": "Текст",
    "photo": "Фото",
    "video": "Видео",
    "video_note": "Видеокружок",
    "document": "Документ",
    "voice": "Голосовое сообщение",
    "audio": "Аудио",
    "animation": "GIF",
    "sticker": "Стикер",
    "contact": "Контакт",
    "location": "Геопозиция",
    "venue": "Место",
    "poll": "Опрос",
    "dice": "Игровой эмодзи",
    "game": "Игра",
    "story": "История",
    "paid_media": "Платное медиа",
    "web_app_data": "Ответ приложения Telegram",
    "gift": "Подарок",
}
_FILE_TYPES = {
    "video", "video_note", "document", "voice", "audio", "animation", "sticker",
}
_BITRIX_COMMENT_MAX = 3500


def message_type_label(message: Message) -> str:
    kind = message.content_type.value
    if kind == "unknown":
        extra = message.model_extra or {}
        # В новых версиях API поле контента может быть ещё неизвестно aiogram.
        if extra:
            kind = ", ".join(sorted(extra))
    return _TYPE_LABELS.get(kind, f"Сообщение Telegram ({kind})")


def describe_message(message: Message) -> str:
    label = message_type_label(message)
    body = (message.text or message.caption or "").strip()
    if message.sticker and message.sticker.emoji:
        label += f" {message.sticker.emoji}"
    if message.document and message.document.file_name:
        label += f" · {message.document.file_name}"
    if message.contact:
        contact = message.contact
        label += f" · {contact.first_name} {contact.last_name or ''} · {contact.phone_number}"
    if message.location:
        label += f" · {message.location.latitude}, {message.location.longitude}"
    if message.venue:
        label += f" · {message.venue.title} · {message.venue.address}"
    if message.poll:
        label += f" · {message.poll.question}"
    if message.dice:
        label += f" · {message.dice.emoji} {message.dice.value}"
    if message.game:
        label += f" · {message.game.title}"
    return f"{label}\n{body}" if body else label


def truncate_for_bitrix(text: str, limit: int = _BITRIX_COMMENT_MAX) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit - 50].rstrip() + "\n...\n[обрезано]"


def format_message_for_bitrix(message: Message, *, limit: int | None = _BITRIX_COMMENT_MAX) -> str:
    description = describe_message(message)
    kind = message.content_type.value
    attachment = message.photo[-1] if message.photo else (
        getattr(message, kind, None) if kind in _FILE_TYPES else None
    )
    if attachment:
        description += f"\n[{kind}] file_id={attachment.file_id}"
    return truncate_for_bitrix(description, limit) if limit else description


def format_message_for_log(message: Message) -> str:
    return format_message_for_bitrix(message)
