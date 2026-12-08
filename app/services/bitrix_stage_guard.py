# app/services/bitrix_stage_guard.py
"""
Любая активность клиента возвращает сделку в работу («1 касание»),
если она застряла в «мёртвых» стадиях.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from app.integrations.bitrix.client import BitrixClient
from app.services.bitrix_stages import (
    BAD_STATUS_IDS,
    SALES_CATEGORY_ID,
    STATUS_PRODUCT_REQUEST,
    STATUS_FIRST_TOUCH,
    stage_id_for_deal,
    status_from_stage_id,
)

from app.services.locks import client_lock

logger = logging.getLogger(__name__)


async def move_to_first_touch_if_needed(
    bitrix: BitrixClient,
    tg_id: int,
    *,
    deal: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Переводит сделку клиента в стадию «1 касание», если она в «плохой» стадии.

    Возвращает сделку (в том виде, в каком её отдал Bitrix) — вызывающий код
    может переиспользовать её вместо повторного запроса.
    """
    async with client_lock(tg_id):
        if deal is None:
            deal = await bitrix.find_deal_for_telegram_user(tg_id)

        if not deal:
            return None

        stage_id = str(deal.get("STAGE_ID") or "")
        if status_from_stage_id(stage_id) not in BAD_STATUS_IDS:
            return deal

        target_stage = stage_id_for_deal(deal, STATUS_FIRST_TOUCH)
        if stage_id == target_stage:
            return deal

        await bitrix.set_deal_stage(deal_id=deal["ID"], stage_id=target_stage)
        logger.info("Сделка %s переведена в %s (активность клиента)", deal.get("ID"), target_stage)
        return deal


async def move_sales_deal_to_product_request(bitrix: BitrixClient, tg_id: int) -> dict | None:
    async with client_lock(tg_id):
        deal = await bitrix.find_deal_for_telegram_user(tg_id, category_id=SALES_CATEGORY_ID)
        if not deal:
            return None

        stage = str(deal.get("STAGE_ID") or "")
        if stage in {"", "WON", STATUS_PRODUCT_REQUEST} or deal.get("STAGE_SEMANTIC_ID") == "S":
            return deal

        try:
            await bitrix.set_deal_stage(deal_id=deal["ID"], stage_id=STATUS_PRODUCT_REQUEST)
        except Exception:
            logger.exception("Не удалось перевести сделку %s в «Заявка на продукт»", deal["ID"])
            return deal

        logger.info("Сделка %s переведена в «Заявка на продукт»", deal["ID"])
        return {**deal, "STAGE_ID": STATUS_PRODUCT_REQUEST}


async def set_deal_stage_if_current(
    bitrix: BitrixClient,
    *,
    tg_id: int,
    deal_id: str | int,
    expected_stage_id: str,
    target_stage_id: str,
) -> bool:
    """Проверяет стадию перед обновлением сделки из фоновой выборки."""
    async with client_lock(tg_id):
        deal = await bitrix.get_deal(deal_id)
        if deal.get("STAGE_ID") != expected_stage_id:
            return False
        await bitrix.set_deal_stage(deal_id=deal_id, stage_id=target_stage_id)
        return True
