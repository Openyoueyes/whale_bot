# app/services/request_service.py
"""
Заявки клиента из витрин бота (Премиум, роботы и т.п.).

Раньше это были два почти идентичных файла (prem_service / robots_service),
отличавшихся только заголовками. Теперь один сценарий с параметром.
"""

from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.types import User

from app.bot.keyboards.dialog import reply_to_client_kb
from app.integrations.bitrix.client import BitrixClient
from app.services.auto_followup_service import mark_activity
from app.services.bitrix_presenter import DealCard, build_deal_card, comment_safe, load_deal_card
from app.services.bitrix_stage_guard import move_sales_deal_to_product_request
from app.services.notify_service import notify_managers


logger = logging.getLogger(__name__)
bitrix_client = BitrixClient()


async def register_product_request(tg_id: int) -> DealCard:
    try:
        await mark_activity(tg_id)
    except Exception:
        logger.exception("Не удалось отметить активность по заявке tg_id=%s", tg_id)

    try:
        deal = await move_sales_deal_to_product_request(bitrix_client, tg_id)
    except Exception:
        logger.exception("Не удалось найти сделку в продажах по заявке tg_id=%s", tg_id)
        deal = None

    return await build_deal_card(deal) if deal else await load_deal_card(tg_id)


async def create_client_request(
    bot: Bot,
    tg_user: User,
    *,
    source: str,
    notify_title: str,
    comment_title: str,
    product_request: bool = True,
) -> None:
    """
    Общий сценарий заявки:
      - находим сделку клиента,
      - пишем комментарий в таймлайн,
      - уведомляем менеджеров с кнопкой «Ответить клиенту».
    """
    tg_id = tg_user.id
    username = tg_user.username or "нет"
    full_name = tg_user.full_name

    card = await register_product_request(tg_id) if product_request else await load_deal_card(tg_id)

    await comment_safe(
        card.deal_id,
        (
            f"{comment_title}\n\n"
            f"Источник: {source}\n"
            f"Тег: {card.tag_text}\n"
            f"TG ID: {tg_id}\n"
            f"Username: @{username}\n"
            f"Имя: {full_name}\n"
            f"Ответственный: {card.responsible}"
        ),
    )

    await notify_managers(
        bot,
        (
            f"{notify_title}\n\n"
            f"{card.link_text}\n\n"
            f"Тег: {card.tag_text}\n"
            f"<b>Ответственный:</b> {card.responsible}\n"
            f"<b>Источник:</b> {source}\n"
            f"<b>TG ID:</b> <code>{tg_id}</code>\n"
            f"<b>Username:</b> @{username}\n"
            f"<b>Имя:</b> {full_name}"
        ),
        reply_markup=reply_to_client_kb(tg_id, card.deal_id),
    )


async def create_prem_request(bot: Bot, tg_user: User, source: str) -> None:
    """Заявка из раздела «Whale Профит»."""
    await create_client_request(
        bot,
        tg_user,
        source=source,
        notify_title="📩 <b>Новая заявка на прем</b>",
        comment_title="Заявка на прем из Telegram бота",
    )


async def create_product_request(bot: Bot, tg_user: User, source: str) -> None:
    """Заявка из раздела «Торговые роботы»."""
    await create_client_request(
        bot,
        tg_user,
        source=source,
        notify_title="🆕 <b>Новая заявка (Роботы)</b>",
        comment_title="Заявка из Telegram бота (Роботы)",
    )


async def create_channel_click_request(bot: Bot, tg_user: User, source: str) -> None:
    """
    Клиент перешёл по кнопке «ПОЛУЧИТЬ» из Telegram-канала
    (deep-link вида t.me/<bot>?start=prem_robo) и увидел меню продуктов.
    Сам выбор продукта фиксируется отдельно, см. create_product_choice_request.
    """
    await create_client_request(
        bot,
        tg_user,
        source=source,
        notify_title="🐋 <b>Переход из канала</b> — показано меню продуктов",
        comment_title="Переход из Telegram-канала по кнопке «ПОЛУЧИТЬ»",
        product_request=False,
    )


async def create_product_choice_request(
    bot: Bot,
    tg_user: User,
    *,
    product_name: str,
    source: str,
) -> None:
    """Клиент выбрал конкретный продукт в меню после перехода из канала."""
    await create_client_request(
        bot,
        tg_user,
        source=source,
        notify_title=f"🔥 <b>Новая заявка: {product_name}</b>",
        comment_title=f"Заявка из Telegram-канала — продукт: {product_name}",
    )
