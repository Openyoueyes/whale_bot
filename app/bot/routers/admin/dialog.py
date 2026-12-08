# app/bot/routers/admin/dialog.py

from __future__ import annotations

from aiogram import Router, F
from aiogram.filters import Command, StateFilter
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext

from app.bot.filters.admin import AdminFilter
from app.bot.keyboards.common import cancel_inline_kb
from app.config import BITRIX_FIELD_TG_ID_DEAL
from app.integrations.bitrix.client import BitrixClient
from app.services.bitrix_presenter import comment_safe
from app.services.bitrix_stages import STATUS_DUPLICATE, status_from_stage_id
from app.services.message_formatters import format_message_for_bitrix

router = Router(name="admin-dialog")

router.message.filter(AdminFilter())
router.callback_query.filter(AdminFilter())

bitrix_client = BitrixClient()

MANAGER_PREFIX = "Менеджер WhaleTrade ответил:\n\n"


class AdminDialogStates(StatesGroup):
    replying_to_client = State()
    direct_send_waiting_tg_id = State()
    direct_send_waiting_content = State()  # одно состояние для любого типа


def _prefix_entities(entities):
    offset = len(MANAGER_PREFIX.encode("utf-16-le")) // 2
    return [entity.model_copy(update={"offset": entity.offset + offset}) for entity in entities or ()]


async def _deliver_manager_message(message: Message, tg_id: int) -> int:
    if message.text and len(MANAGER_PREFIX + message.text) <= 4096:
        sent = await message.bot.send_message(
            tg_id, MANAGER_PREFIX + message.text, parse_mode=None,
            entities=_prefix_entities(message.entities),
        )
        return sent.message_id

    kwargs = {}
    if message.content_type.value in {"photo", "video", "document", "animation", "audio", "voice"}:
        caption = MANAGER_PREFIX + (message.caption or "")
        if len(caption) <= 1024:
            kwargs.update(caption=caption, caption_entities=_prefix_entities(message.caption_entities), parse_mode=None)

    sent = await message.bot.copy_message(
        chat_id=tg_id, from_chat_id=message.chat.id, message_id=message.message_id,
        **kwargs,
    )
    return sent.message_id


async def _send_manager_reply(
    message: Message, state: FSMContext, tg_id: int, title: str, preferred_deal: str | None = None,
) -> None:
    await state.clear()
    try:
        sent_id = await _deliver_manager_message(message, tg_id)
    except Exception:
        await message.answer("Telegram не подтвердил отправку. Проверьте диалог перед повтором.")
        return

    deal = None
    if preferred_deal:
        try:
            candidate = await bitrix_client.get_deal(preferred_deal)
            if (
                str(candidate.get(BITRIX_FIELD_TG_ID_DEAL)) == str(tg_id)
                and status_from_stage_id(candidate.get("STAGE_ID")) != STATUS_DUPLICATE
            ):
                deal = candidate
        except Exception:
            pass
    if not deal:
        try:
            deal = await bitrix_client.find_deal_for_telegram_user(tg_id)
        except Exception:
            pass

    recorded = deal and await comment_safe(
        str(deal["ID"]),
        f"{title}\nTelegram message ID: {sent_id}\n\n{format_message_for_bitrix(message)}",
    )
    await message.answer(
        "Telegram принял сообщение. Запись в Bitrix24 сохранена."
        if recorded else "Telegram принял сообщение. Запись в Bitrix24 не сохранилась."
    )


# ---------- ОТВЕТ ПО КНОПКЕ "Ответить клиенту" ----------

@router.callback_query(F.data.startswith("reply_to_client:"))
async def start_reply_to_client(callback: CallbackQuery, state: FSMContext):
    await callback.answer()

    if not callback.message:
        return

    _, _, payload = callback.data.partition("reply_to_client:")
    try:
        tg_id_str, deal_part = payload.split(":", 1)
    except ValueError:
        await callback.message.answer("Некорректные данные для ответа клиенту.")
        return

    try:
        tg_id = int(tg_id_str)
    except ValueError:
        await callback.message.answer("Некорректный Telegram ID клиента.")
        return

    await state.set_state(AdminDialogStates.replying_to_client)
    await state.update_data(reply_tg_id=tg_id, reply_deal_id=deal_part if deal_part.isdigit() else None)

    await callback.message.answer(
        f"Ответ клиенту (TG ID: {tg_id}).\n"
        f"Отправьте сообщение (любой тип: текст/фото/видео/voice/документ и т.д.).\n\n"
        f"Отмена — кнопкой ниже.",
        reply_markup=cancel_inline_kb(),
    )


@router.message(StateFilter(AdminDialogStates.replying_to_client))
async def send_reply_to_client(message: Message, state: FSMContext):
    data = await state.get_data()
    if "reply_tg_id" not in data:
        await message.answer("Не удалось определить клиента для ответа. Попробуйте ещё раз.")
        await state.clear()
        return

    await _send_manager_reply(
        message, state, data["reply_tg_id"], "Ответ менеджера из Telegram бота", data.get("reply_deal_id"),
    )


# ---------- /send_to: ОТПРАВИТЬ ПО TG ID (любой тип) ----------

@router.message(Command("send_to"))
async def cmd_send_to(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(AdminDialogStates.direct_send_waiting_tg_id)
    await message.answer(
        "Введите Telegram ID клиента, которому нужно отправить сообщение.\n"
        "Пример: 8129274236\n\n"
        "Отмена — кнопкой ниже.",
        reply_markup=cancel_inline_kb(),
    )


@router.message(StateFilter(AdminDialogStates.direct_send_waiting_tg_id))
async def get_tg_id_for_direct_send(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    try:
        tg_id = int(raw)
    except ValueError:
        await message.answer("Некорректный Telegram ID. Введите только число.")
        return

    await state.update_data(direct_tg_id=tg_id)
    await state.set_state(AdminDialogStates.direct_send_waiting_content)
    await message.answer(
        "Теперь отправьте сообщение клиенту (любой тип: текст/фото/видео/voice/документ/кружок и т.д.).\n\n"
        "Отмена — кнопкой ниже.",
        reply_markup=cancel_inline_kb(),
    )


@router.message(StateFilter(AdminDialogStates.direct_send_waiting_content))
async def send_direct_to_client(message: Message, state: FSMContext):
    data = await state.get_data()

    tg_id = data.get("direct_tg_id")
    if not tg_id:
        await message.answer("Не удалось определить Telegram ID клиента. Попробуйте ещё раз.")
        await state.clear()
        return

    await _send_manager_reply(
        message, state, int(tg_id), "Исходящее сообщение менеджера из Telegram бота (/send_to)",
    )
