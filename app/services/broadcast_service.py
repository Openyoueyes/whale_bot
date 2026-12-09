# app/services/broadcast_service.py
"""
Групповая рассылка по сделкам из Bitrix.

Ключевая идея: список сделок уже загружен на этапе выбора получателей, поэтому
в цикле отправки мы НЕ ходим в Bitrix за той же сделкой заново. На получателя
остаётся максимум один запрос (комментарий в таймлайн) плюс контакт, если в
тексте есть подстановка {name}.
"""

from __future__ import annotations

import asyncio
import logging
import re
from enum import Enum
from html import escape
from typing import Any, Dict, Literal, Mapping, Optional

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, TelegramNetworkError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.config import BITRIX_FIELD_TG_ID_DEAL, BROADCAST_DELAY_SECONDS
from app.integrations.bitrix.client import BitrixClient
from app.services.bitrix_stage_guard import set_deal_stage_if_current
from app.services.bitrix_stages import (
    STATUS_DUPLICATE, STATUS_REVISION, STATUS_UNAVAILABLE, stage_id_for_deal, status_from_stage_id,
)
from app.services.broadcast_history import finish_run, record_delivery

logger = logging.getLogger(__name__)

bitrix_client = BitrixClient()


class BroadcastScope(str, Enum):
    ALL = "all"
    PIPELINE = "pipeline"
    STAGE = "stage"


QuizButtonMode = Optional[Literal["add", "remove"]]  # None = оставить как есть

# tg_id -> сделка Bitrix
Recipients = Dict[int, Dict[str, Any]]

# =========================
# получатели
# =========================


async def collect_recipients(
    scope: BroadcastScope,
    category_id: int | None = None,
    stage_id: str | None = None,
    *,
    assigned_by_id: int | None = None,
) -> Recipients:
    if scope != BroadcastScope.ALL and category_id is None:
        return {}
    if scope == BroadcastScope.STAGE and not stage_id:
        return {}

    deals = await bitrix_client.list_deals_for_broadcast(
        category_id=category_id if scope != BroadcastScope.ALL else None,
        stage_id=stage_id if scope == BroadcastScope.STAGE else None,
        assigned_by_id=assigned_by_id,
    )
    recipients: Recipients = {}
    for deal in deals:
        if status_from_stage_id(deal.get("STAGE_ID")) == STATUS_DUPLICATE:
            continue
        if assigned_by_id is not None and str(deal.get("ASSIGNED_BY_ID")) != str(assigned_by_id):
            continue
        try:
            tg_id = int(deal[BITRIX_FIELD_TG_ID_DEAL])
            deal_id = int(deal["ID"])
        except (KeyError, TypeError, ValueError):
            continue
        if tg_id > 0 and deal_id > int(recipients.get(tg_id, {}).get("ID", 0)):
            recipients[tg_id] = deal

    return recipients


async def _move_deal_to_blocked_stage(tg_id: int, deal: Dict[str, Any]) -> None:
    """Клиент заблокировал бота — уводим сделку в стадию недоставки."""
    deal_id = deal.get("ID")
    if not deal_id:
        return

    try:
        moved = await set_deal_stage_if_current(
            bitrix_client,
            tg_id=tg_id,
            deal_id=deal_id,
            expected_stage_id=deal.get("STAGE_ID"),
            target_stage_id=stage_id_for_deal(deal, STATUS_UNAVAILABLE),
        )
        if not moved:
            return
    except Exception:
        logger.warning("Не удалось перевести сделку %s в стадию недоставки", deal_id)
        return

    try:
        await bitrix_client.add_deal_timeline_comment(
            deal_id,
            "⛔️ Пользователь заблокировал бота — авто-перенос в стадию недоставки (broadcast).",
        )
    except Exception:
        logger.warning("Не удалось прокомментировать недоставку в сделке %s", deal_id)


# =========================
# кнопки
# =========================


def _quiz_start_kb(text: str = "🧠 Пройти проф-тест трейдера") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data="quiz:start")]]
    )


def _compute_target_reply_markup(
    *,
    mode: QuizButtonMode,
    quiz_button_text: str,
    original_reply_markup: InlineKeyboardMarkup | None,
) -> InlineKeyboardMarkup | None:
    """
    Какая клавиатура должна остаться у скопированного сообщения:
      None (keep) — оригинальная, remove — никакой, add — кнопка теста.
    """
    if mode == "remove":
        return None
    if mode == "add":
        return _quiz_start_kb(text=quiz_button_text)
    return original_reply_markup


# =========================
# персонализация
# =========================


async def _first_name_from_deal(deal: Dict[str, Any]) -> Optional[str]:
    """
    Имя берём из контакта сделки: CONTACT_ID уже есть в загруженной сделке,
    поэтому нужен только crm.contact.get.
    """
    contact_id = deal.get("CONTACT_ID")

    if not contact_id:
        contact_ids = deal.get("CONTACT_IDS") or []
        if isinstance(contact_ids, list) and contact_ids:
            first = contact_ids[0]
            contact_id = first.get("CONTACT_ID") if isinstance(first, dict) else first

    if not contact_id:
        return None

    try:
        contact = await bitrix_client.get_contact(contact_id)
    except Exception:
        return None

    name_raw = (contact.get("NAME") or "").strip()
    if not name_raw:
        return None

    return re.split(r"\s+", name_raw)[0].strip() or None


_COPYABLE_TYPES = {
    "text", "photo", "video", "video_note", "document", "voice", "audio",
    "animation", "sticker", "contact", "location", "venue", "poll", "dice", "game",
}


def is_broadcast_message_supported(message: Message) -> bool:
    if message.media_group_id or message.content_type.value not in _COPYABLE_TYPES:
        return False
    return message.text is None or bool(re.sub(r"[\s\u200b-\u200f\u2060\ufeff]", "", message.text))


async def deliver_broadcast_message(
    bot: Bot,
    tg_id: int,
    source: Message,
    mode: QuizButtonMode,
    *,
    name: str | None = None,
) -> int:
    markup = _compute_target_reply_markup(
        mode=mode, quiz_button_text="🎯 Пройти тест", original_reply_markup=source.reply_markup,
    )
    original = source.text or source.caption or ""
    personalized = name is not None and "{name}" in original
    kwargs = {"reply_markup": markup}
    if personalized:
        html = source.html_text.replace("{name}", escape(name))
        kwargs["parse_mode"] = "HTML"
        key = "text" if source.text else "caption"
        kwargs[key] = html

    if source.text:
        if not personalized:
            kwargs.update(text=source.text, entities=source.entities, parse_mode=None)
        sent = await bot.send_message(tg_id, **kwargs)
    else:
        if source.caption is not None and not personalized:
            kwargs.update(caption=source.caption, caption_entities=source.caption_entities, parse_mode=None)
        sent = await bot.copy_message(
            chat_id=tg_id, from_chat_id=source.chat.id, message_id=source.message_id, **kwargs,
        )
    return sent.message_id


async def _send_one(bot, tg_id, deal, source, mode, name):
    for attempt in range(2):
        try:
            message_id = await deliver_broadcast_message(bot, tg_id, source, mode, name=name)
            return ("accepted", message_id, None) if message_id else ("unknown", None, "MissingMessageId")
        except TelegramRetryAfter as error:
            if attempt == 0:
                await asyncio.sleep(error.retry_after)
                continue
            return "failed", None, "TelegramRetryAfter"
        except TelegramForbiddenError:
            await _move_deal_to_blocked_stage(tg_id, deal)
            return "failed", None, "TelegramForbiddenError"
        except TelegramBadRequest as error:
            reason = str(error).lower()
            if "chat not found" in reason or "user is deactivated" in reason:
                await _move_deal_to_blocked_stage(tg_id, deal)
            return "failed", None, "TelegramBadRequest"
        except (TelegramNetworkError, TimeoutError) as error:
            # При неизвестном результате повтор может отправить вторую копию.
            return "unknown", None, type(error).__name__
        except Exception as error:
            return "unknown", None, type(error).__name__


async def send_message_broadcast(
    bot: Bot,
    recipients: Mapping[int, Dict[str, Any]],
    *,
    run_id: int,
    source: Message,
    body: str,
    quiz_button_mode: QuizButtonMode = None,
    source_stage_id: str | None = None,
) -> None:
    recheck_unavailable = status_from_stage_id(source_stage_id) == STATUS_UNAVAILABLE
    for tg_id, deal in recipients.items():
        name = None
        if "{name}" in (source.text or source.caption or ""):
            name = await _first_name_from_deal(deal) or "трейдер"
        await record_delivery(run_id, tg_id, status="sending")
        status, message_id, failure = await _send_one(bot, tg_id, deal, source, quiz_button_mode, name)
        await record_delivery(
            run_id, tg_id, status=status, telegram_message_id=message_id, failure=failure,
            crm_status="pending" if status == "accepted" else None,
        )
        if status == "accepted":
            stage_note = ""
            previous_stage = deal.get("STAGE_ID")
            if recheck_unavailable and status_from_stage_id(previous_stage) == STATUS_UNAVAILABLE:
                try:
                    moved = await set_deal_stage_if_current(
                        bitrix_client,
                        tg_id=tg_id,
                        deal_id=deal["ID"],
                        expected_stage_id=previous_stage,
                        target_stage_id=stage_id_for_deal(deal, STATUS_REVISION),
                    )
                    if moved:
                        stage_note = "Сделка переведена в «Не отвечает».\n"
                except Exception:
                    logger.warning("Рассылка %s: не удалось перевести сделку %s в «Не отвечает»", run_id, deal["ID"])
            actual_body = body.replace("{name}", name) if name is not None else body
            chunks = [actual_body[i:i + 3100] for i in range(0, len(actual_body), 3100)]
            crm_status = "saved"
            try:
                for index, chunk in enumerate(chunks, 1):
                    await bitrix_client.add_deal_timeline_comment(
                        deal["ID"],
                        f"📢 Групповая рассылка из Telegram бота №{run_id} ({index}/{len(chunks)})\n"
                        f"Telegram принял сообщение №{message_id}\n{stage_note}\n"
                        f"Текст/содержимое рассылки:\n{chunk}",
                    )
            except Exception:
                crm_status = "failed"
                logger.warning("Не удалось полностью записать рассылку %s в сделку %s", run_id, deal["ID"])
            await record_delivery(run_id, tg_id, crm_status=crm_status)
        else:
            logger.warning("Рассылка %s, сделка %s: %s (%s)", run_id, deal["ID"], status, failure)

        if BROADCAST_DELAY_SECONDS > 0:
            await asyncio.sleep(BROADCAST_DELAY_SECONDS)

    await finish_run(run_id)
