# app/services/dialog_service.py

from __future__ import annotations

import logging
from html import escape
from typing import Any, Dict, Optional

from aiogram import Bot
from aiogram.types import Message, ReplyParameters

from app.bot.keyboards.dialog import reply_to_client_kb
from app.config import ADMIN_IDS, GROUP_CHAT_MESSAGES_BOT_ID
from app.services.bitrix_presenter import DealCard, build_deal_card, comment_safe, load_deal_card
from app.services.message_formatters import describe_message, format_message_for_bitrix

logger = logging.getLogger(__name__)


async def process_client_message(
    bot: Bot,
    message: Message,
    *,
    deal: Optional[Dict[str, Any]] = None,
) -> DealCard:
    """
    Любое сообщение клиента (текст/фото/видео/голос/файл/...):
    - находим сделку,
    - пишем в таймлайн,
    - шлём менеджерам карточку + копию оригинала.

    deal — уже загруженная сделка (её отдаёт BitrixStageGuardMiddleware),
    чтобы не спрашивать Bitrix дважды на одно сообщение.

    Возвращает карточку сделки: вызывающий код дописывает в тот же таймлайн
    (например, авто-ответ по триггеру) без повторного поиска сделки.
    """
    from_user = message.from_user
    if not from_user:
        return DealCard()

    tg_id = from_user.id

    card = await build_deal_card(deal) if deal else await load_deal_card(tg_id)

    await comment_safe(
        card.deal_id,
        "Сообщение от клиента из Telegram бота:\n\n" f"{format_message_for_bitrix(message)}",
    )

    admin_card = (
        "Новое сообщение от клиента\n"
        "----------------------------------------\n"
        f"{card.link_text}\n"
        "----------------------------------------\n"
        f"Тег: {escape(card.tag_text or 'нет')}\n"
        f"Ответственный: {escape(card.responsible)}\n"
        f"TG ID: <code>{tg_id}</code>\n"
        f"Username: @{escape(from_user.username or 'нет')}\n"
        f"Имя: {escape(from_user.full_name)}\n\n"
        f"{escape(describe_message(message)[:1400])}"
    )

    kb = reply_to_client_kb(tg_id, card.deal_id)

    # Менеджерам: карточка + копия исходного сообщения (чтобы видеть медиа как есть).
    targets: list[tuple[int, bool]] = [(admin_id, True) for admin_id in ADMIN_IDS]
    if GROUP_CHAT_MESSAGES_BOT_ID:
        targets.append((GROUP_CHAT_MESSAGES_BOT_ID, False))

    for chat_id, with_kb in targets:
        try:
            notification = await bot.send_message(
                chat_id,
                admin_card,
                reply_markup=kb if with_kb else None,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as error:
            logger.warning("Ошибка отправки карточки в чат %s: %s", chat_id, type(error).__name__)
            notification = None

        if message.text and notification and len(describe_message(message)) <= 1400:
            continue
        reply = ReplyParameters(message_id=notification.message_id, allow_sending_without_reply=True) if notification else None
        try:
            await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                reply_parameters=reply,
            )
        except Exception as error:
            logger.warning(
                "Ошибка копирования входящего deal_id=%s tg_id=%s message_id=%s type=%s: %s",
                card.deal_id, tg_id, message.message_id, message.content_type.value, type(error).__name__,
            )
            if notification:
                try:
                    await bot.send_message(
                        chat_id, "Telegram не позволил приложить оригинал сообщения.",
                        reply_parameters=reply,
                    )
                except Exception:
                    logger.warning("Ошибка отправки статуса копирования в чат %s", chat_id)

    try:
        await message.answer("Сообщение передано, ожидайте ответ менеджера.")
    except Exception:
        logger.warning("Не удалось подтвердить приём сообщения клиенту %s", tg_id)

    return card
