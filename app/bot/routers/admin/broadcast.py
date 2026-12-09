from __future__ import annotations

from collections import Counter
import logging
from secrets import token_urlsafe

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext
from aiogram.utils.serialization import deserialize_telegram_object_to_python

from app.bot.keyboards.common import cancel_inline_kb
from app.config import BROADCAST_ADMIN_IDS, BROADCAST_MANAGER_MAP
from app.integrations.bitrix.client import BitrixClient
from app.services.broadcast_history import create_broadcast_run, read_broadcast_run
from app.services.locks import client_lock
from app.services.broadcast_service import (
    BroadcastScope,
    collect_recipients,
    deliver_broadcast_message,
    is_broadcast_message_supported,
    send_message_broadcast,
)
from app.bot.filters.admin import AdminFilter
from app.services.message_formatters import format_message_for_bitrix, message_type_label

router = Router(name="admin-broadcast")
router.message.filter(AdminFilter(), F.chat.type == "private")
router.callback_query.filter(AdminFilter(), F.message.chat.type == "private")

bitrix_client = BitrixClient()
logger = logging.getLogger(__name__)
_active_recipients: dict[int, set[int]] = {}
_active_run_ids: set[int] = set()


def _has_broadcast_access(admin_id: int) -> bool:
    return admin_id in BROADCAST_ADMIN_IDS or admin_id in BROADCAST_MANAGER_MAP


async def _collect_for_admin(admin_id: int, data: dict):
    return await collect_recipients(
        BroadcastScope(data["scope"]),
        category_id=data.get("category_id"),
        stage_id=data.get("stage_id"),
        assigned_by_id=None if admin_id in BROADCAST_ADMIN_IDS else BROADCAST_MANAGER_MAP[admin_id],
    )


class BroadcastStates(StatesGroup):
    choosing_scope = State()
    choosing_pipeline = State()
    choosing_stage = State()

    choosing_button_mode = State()
    entering_message = State()
    confirming = State()


def _scope_kb(admin_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Все сделки" if admin_id in BROADCAST_ADMIN_IDS else "Все мои сделки", callback_data="broadcast_scope:all")],
            [InlineKeyboardButton(text="🧭 По воронке", callback_data="broadcast_scope:pipeline")],
            [InlineKeyboardButton(text="🎯 По стадии", callback_data="broadcast_scope:stage")],
        ]
    )


def _button_mode_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Как есть (сохранить кнопки как в сообщении)", callback_data="broadcast_btn:keep")],
            [InlineKeyboardButton(text="➕ Добавить кнопку теста", callback_data="broadcast_btn:add_quiz")],
            [InlineKeyboardButton(text="➖ Убрать inline-кнопки", callback_data="broadcast_btn:remove")],
        ]
    )


async def _ask_button_mode(message_or_callback_message: Message, state: FSMContext) -> None:
    await state.set_state(BroadcastStates.choosing_button_mode)
    await message_or_callback_message.answer(
        "Выберите, что делать с кнопками в рассылке:\n\n"
        "✅ Как есть — рассылка 1:1 (кнопки сохранятся если были)\n"
        "➕ Добавить кнопку теста — всем поставим кнопку «Пройти тест»\n"
        "➖ Убрать — снимем любые inline-кнопки\n\n"
        "Отмена — кнопкой ниже.",
        reply_markup=cancel_inline_kb(),
    )
    await message_or_callback_message.answer("Режим кнопок:", reply_markup=_button_mode_kb())


@router.message(Command("broadcast"))
async def cmd_broadcast_start(message: Message, state: FSMContext):
    admin_id = message.from_user.id
    if not _has_broadcast_access(admin_id):
        await message.answer("Для этого аккаунта не настроено право рассылки. Нужна привязка к ответственному в Bitrix24.")
        return
    if admin_id in _active_recipients:
        await message.answer("Рассылка уже выполняется. Результат можно посмотреть через /broadcast_status.")
        return
    await state.clear()
    await state.set_state(BroadcastStates.choosing_scope)

    await message.answer(
        ("Выберите охват рассылки по всем сделкам.\n\n" if admin_id in BROADCAST_ADMIN_IDS else
         "Рассылка доступна по сделкам, где вы ответственный в Bitrix24. Выберите охват.\n\n")
        +
        "Отмена — кнопкой ниже.",
        reply_markup=cancel_inline_kb(),
    )
    await message.answer(
        "Кликните на нужный вариант:",
        reply_markup=_scope_kb(admin_id),
    )


@router.callback_query(
    BroadcastStates.choosing_scope,
    F.data.startswith("broadcast_scope:"),
)
async def choose_scope(callback: CallbackQuery, state: FSMContext):
    await callback.answer()

    if not callback.message:
        await state.clear()
        return

    _, _, scope_raw = callback.data.partition("broadcast_scope:")

    if scope_raw == "all":
        await state.update_data(scope=BroadcastScope.ALL.value, category_id=None, stage_id=None)
        await _ask_button_mode(callback.message, state)
        return

    if scope_raw == "pipeline":
        await state.update_data(scope=BroadcastScope.PIPELINE.value, stage_id=None)
        await state.set_state(BroadcastStates.choosing_pipeline)

        try:
            categories = await bitrix_client.list_categories()
        except Exception:
            categories = None

        if not categories:
            await state.clear()
            await callback.message.answer("Не удалось получить список воронок из Bitrix. Попробуйте позже.")
            return

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"{c['NAME']} (ID {c['ID']})", callback_data=f"broadcast_pipeline:{c['ID']}")]
                for c in categories
            ]
        )

        await callback.message.answer(
            "Режим: 🧭 рассылка по воронке.\n\n"
            "1) Выберите воронку ниже.\n"
            "2) Затем выберите режим кнопок.\n"
            "3) Затем отправьте сообщение рассылки (любой тип).\n\n"
            "Отмена — кнопкой ниже.",
            reply_markup=cancel_inline_kb(),
        )
        await callback.message.answer("Список воронок:", reply_markup=kb)
        return

    if scope_raw == "stage":
        await state.update_data(scope=BroadcastScope.STAGE.value)
        await state.set_state(BroadcastStates.choosing_pipeline)

        try:
            categories = await bitrix_client.list_categories()
        except Exception:
            categories = None

        if not categories:
            await state.clear()
            await callback.message.answer("Не удалось получить список воронок из Bitrix. Попробуйте позже.")
            return

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(
                    text=f"{c['NAME']} (ID {c['ID']})",
                    callback_data=f"broadcast_pipeline_for_stage:{c['ID']}",
                )]
                for c in categories
            ]
        )

        await callback.message.answer(
            "Режим: 🎯 рассылка по стадии.\n\n"
            "1) Выберите воронку.\n"
            "2) Выберите стадию.\n"
            "3) Затем выберите режим кнопок.\n"
            "4) Отправьте сообщение рассылки (любой тип).\n\n"
            "Отмена — кнопкой ниже.",
            reply_markup=cancel_inline_kb(),
        )
        await callback.message.answer("Список воронок:", reply_markup=kb)
        return

    await state.clear()
    await callback.message.answer("Неизвестный режим рассылки. Запустите заново: /broadcast")


@router.callback_query(
    BroadcastStates.choosing_pipeline,
    F.data.startswith("broadcast_pipeline:"),
)
async def choose_pipeline_for_pipeline(callback: CallbackQuery, state: FSMContext):
    await callback.answer()

    if not callback.message:
        await state.clear()
        return

    _, _, id_str = callback.data.partition("broadcast_pipeline:")

    try:
        category_id = int(id_str)
    except ValueError:
        await state.clear()
        await callback.message.answer("Некорректный ID воронки. Запустите заново: /broadcast")
        return

    await state.update_data(category_id=category_id, stage_id=None)

    await callback.message.answer(f"Охват: воронка ID={category_id}.")
    await _ask_button_mode(callback.message, state)


@router.callback_query(
    BroadcastStates.choosing_pipeline,
    F.data.startswith("broadcast_pipeline_for_stage:"),
)
async def choose_pipeline_for_stage(callback: CallbackQuery, state: FSMContext):
    await callback.answer()

    if not callback.message:
        await state.clear()
        return

    _, _, id_str = callback.data.partition("broadcast_pipeline_for_stage:")

    try:
        category_id = int(id_str)
    except ValueError:
        await state.clear()
        await callback.message.answer("Некорректный ID воронки. Запустите заново: /broadcast")
        return

    await state.update_data(category_id=category_id)
    await state.set_state(BroadcastStates.choosing_stage)

    try:
        stages = await bitrix_client.list_stages(category_id)
    except Exception:
        stages = None

    if not stages:
        await state.clear()
        await callback.message.answer("Не удалось получить список стадий. Попробуйте позже.")
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text=f"{s['NAME']} ({s['STATUS_ID']})",
                callback_data=f"broadcast_stage:{s['STATUS_ID']}",
            )]
            for s in stages
        ]
    )

    await callback.message.answer(
        f"Выбрана воронка ID={category_id}.\n"
        "Теперь выберите стадию:",
        reply_markup=kb,
    )
    await callback.message.answer(
        "Отмена — кнопкой ниже.",
        reply_markup=cancel_inline_kb(),
    )


@router.callback_query(
    BroadcastStates.choosing_stage,
    F.data.startswith("broadcast_stage:"),
)
async def choose_stage(callback: CallbackQuery, state: FSMContext):
    await callback.answer()

    if not callback.message:
        await state.clear()
        return

    _, _, stage_id = callback.data.partition("broadcast_stage:")
    if not stage_id:
        await state.clear()
        await callback.message.answer("Некорректная стадия. Запустите заново: /broadcast")
        return

    await state.update_data(stage_id=stage_id)

    data = await state.get_data()
    category_id = data.get("category_id")

    await callback.message.answer(f"Охват: стадия {stage_id} в воронке ID={category_id}.")
    await _ask_button_mode(callback.message, state)


@router.callback_query(
    BroadcastStates.choosing_button_mode,
    F.data.startswith("broadcast_btn:"),
)
async def choose_button_mode(callback: CallbackQuery, state: FSMContext):
    await callback.answer()

    if not callback.message:
        await state.clear()
        return

    _, _, mode_raw = callback.data.partition("broadcast_btn:")

    quiz_button_mode = None
    if mode_raw == "add_quiz":
        quiz_button_mode = "add"
    elif mode_raw == "remove":
        quiz_button_mode = "remove"
    elif mode_raw == "keep":
        quiz_button_mode = None
    else:
        await state.clear()
        await callback.message.answer("Неизвестный режим кнопок. Запустите заново: /broadcast")
        return

    await state.update_data(quiz_button_mode=quiz_button_mode)
    await state.set_state(BroadcastStates.entering_message)

    human = "как есть (сохранить)" if quiz_button_mode is None else ("добавить кнопку теста" if quiz_button_mode == "add" else "убрать кнопки")
    await callback.message.answer(
        f"Режим кнопок: {human}.\n\n"
        "Теперь отправьте сообщение для рассылки (любой тип: текст/фото/видео/voice/файл и т.д.).\n\n"
        "Отмена — кнопкой ниже.",
        reply_markup=cancel_inline_kb(),
    )


def _confirm_keyboard(nonce: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подтвердить отправку", callback_data=f"broadcast_confirm:{nonce}")],
        [InlineKeyboardButton(text="Отмена", callback_data="fsm:cancel")],
    ])


@router.message(BroadcastStates.entering_message)
async def handle_broadcast_message(message: Message, state: FSMContext):
    admin_id = message.from_user.id
    async with client_lock(admin_id):
        if await state.get_state() != BroadcastStates.entering_message.state:
            return
        if not _has_broadcast_access(admin_id):
            await state.clear()
            return
        if not is_broadcast_message_supported(message):
            await message.answer("Отправьте одно сообщение с текстом или отдельное медиа. Альбомы и служебные сообщения не принимаются.")
            return

        data = await state.get_data()
        try:
            recipients = await _collect_for_admin(admin_id, data)
        except Exception as error:
            logger.warning("Ошибка предпросмотра рассылки: %s", type(error).__name__)
            await message.answer("Не удалось получить получателей из Bitrix24. Отправьте исходник ещё раз позже.")
            return
        if not recipients:
            await message.answer("В выбранном охвате нет получателей.")
            return

        try:
            draft = deserialize_telegram_object_to_python(message)
        except Exception as error:
            logger.warning("Не удалось подготовить черновик рассылки: %s", type(error).__name__)
            await message.answer("Не удалось подготовить сообщение. Попробуйте отправить исходник ещё раз.")
            return

        mode = data.get("quiz_button_mode")
        try:
            await deliver_broadcast_message(message.bot, admin_id, message, mode, name="трейдер")
        except Exception as error:
            logger.warning("Не удалось отправить предпросмотр: %s", type(error).__name__)
            await message.answer("Telegram отклонил предпросмотр. Отправьте другой исходник.")
            return

        nonce = token_urlsafe(8)
        await state.update_data(
            draft=draft,
            nonce=nonce,
            preview_count=len(recipients),
        )
        await state.set_state(BroadcastStates.confirming)
        audience = "Все ответственные" if admin_id in BROADCAST_ADMIN_IDS else "Только ваши сделки"
        category = data.get("category_id")
        stage = data.get("stage_id")
        scope = f"Воронка {category}" if category is not None else "Все воронки"
        if stage:
            scope += f" · стадия {stage}"
        text_status = "Без текста или подписи" if not (message.text or message.caption) else "Текст или подпись присутствует"
        await message.answer(
            f"Выше предпросмотр рассылки.\n{audience} · {scope}\n"
            f"Получателей: {len(recipients)}. {message_type_label(message)}. {text_status}.\n\n"
            "Рассылка начнётся после подтверждения.",
            parse_mode=None, reply_markup=_confirm_keyboard(nonce),
        )


@router.callback_query(BroadcastStates.confirming, F.data.startswith("broadcast_confirm:"))
async def confirm_broadcast(callback: CallbackQuery, state: FSMContext):
    admin_id = callback.from_user.id
    async with client_lock(admin_id):
        data = await state.get_data()
        if not _has_broadcast_access(admin_id) or callback.data != f"broadcast_confirm:{data.get('nonce')}":
            await callback.answer("Этот предпросмотр уже неактуален.", show_alert=True)
            return
        if admin_id in _active_recipients:
            await callback.answer("У вас уже выполняется рассылка.", show_alert=True)
            return
        _active_recipients[admin_id] = set()
    run_id = None
    try:
        await callback.answer()
        recipients = await _collect_for_admin(admin_id, data)
        if not recipients:
            await callback.message.answer("Получателей больше нет. Запустите /broadcast заново.")
            await state.clear()
            return
        if len(recipients) != data["preview_count"]:
            nonce = token_urlsafe(8)
            await state.update_data(nonce=nonce, preview_count=len(recipients))
            await callback.message.answer(
                f"Число получателей изменилось: {len(recipients)}. Подтвердите обновлённый охват.",
                reply_markup=_confirm_keyboard(nonce),
            )
            return
        if any(recipients.keys() & ids for actor, ids in _active_recipients.items() if actor != admin_id):
            await callback.message.answer("Часть получателей уже в другой активной рассылке. Подтвердите отправку после её завершения.")
            return
        _active_recipients[admin_id] = set(recipients)

        # Пользователь мог отменить предпросмотр, пока Bitrix возвращал список.
        async with client_lock(admin_id):
            if await state.get_state() != BroadcastStates.confirming.state or (await state.get_data()).get("nonce") != data["nonce"]:
                return
            source = Message.model_validate(data["draft"], context={"bot": callback.bot})
            body = format_message_for_bitrix(source, limit=None)
            run_id = await create_broadcast_run(admin_id, source, body, recipients)
            await state.clear()
        if run_id is None:
            await callback.message.answer("Этот исходник уже запускался. Результат доступен через /broadcast_status.")
            return

        _active_run_ids.add(run_id)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
            await callback.message.answer(f"Рассылка №{run_id} запущена для {len(recipients)} получателей.")
        except Exception:
            logger.warning("Не удалось подтвердить запуск менеджеру для рассылки %s", run_id)
        await send_message_broadcast(
            callback.bot, recipients, run_id=run_id, source=source,
            body=body, quiz_button_mode=data.get("quiz_button_mode"),
            source_stage_id=data.get("stage_id") if data["scope"] == BroadcastScope.STAGE.value else None,
        )
        await _show_status(callback.message, admin_id, run_id)
    except Exception as error:
        logger.warning("Ошибка рассылки %s: %s", run_id, type(error).__name__)
        if run_id is None:
            await callback.message.answer("Не удалось запустить рассылку. Повторите подтверждение позже.")
        else:
            await callback.message.answer(
                f"Рассылка №{run_id} прервалась. Проверьте /broadcast_status {run_id} перед повтором."
            )
    finally:
        _active_recipients.pop(admin_id, None)
        _active_run_ids.discard(run_id)


_DELIVERY_LABELS = {
    "accepted": "Telegram принял",
    "failed": "Telegram отклонил",
    "unknown": "Результат неизвестен",
    "sending": "Telegram ещё не подтвердил",
    "pending": "Отправка не началась",
}
_CRM_LABELS = {"saved": "Записано", "failed": "Ошибка записи", "pending": "Запись не подтверждена"}


async def _show_status(message, admin_id: int, run_id: int | None = None, deal_id: int | None = None):
    run, rows = await read_broadcast_run(admin_id, run_id)
    if run is None:
        await message.answer("Рассылка в вашем журнале не найдена.")
        return
    if deal_id is not None:
        delivery = next((row for row in rows if row.deal_id == deal_id), None)
        if delivery is None:
            await message.answer("Этой сделки нет среди получателей рассылки.")
            return
        await message.answer(
            f"Рассылка №{run.id} · сделка №{deal_id}\n"
            f"Telegram: {_DELIVERY_LABELS[delivery.status]}\n"
            f"ID сообщения: {delivery.telegram_message_id or '—'}\n"
            f"Bitrix24: {_CRM_LABELS.get(delivery.crm_status, '—')}\n\n"
            f"Исходник:\n{run.body[:3500]}",
            parse_mode=None,
        )
        return

    counts = Counter(row.status for row in rows)
    crm = Counter(row.crm_status for row in rows)
    state = "Завершена" if run.finished_at else ("Выполняется" if run.id in _active_run_ids else "Прервана")
    summary = (
        f"Рассылка №{run.id} · {state}\n"
        f"Получателей: {len(rows)}\n"
        f"Telegram принял: {counts['accepted']}\n"
        f"Telegram отклонил: {counts['failed']}\n"
        f"Результат неизвестен или ожидается: {counts['unknown'] + counts['sending']}\n"
        f"Отправка не началась: {counts['pending']}\n"
        f"Записано в Bitrix24: {crm['saved']}\n"
        f"Сбой или ожидание записи в Bitrix24: {crm['failed'] + crm['pending']}"
    )
    issues = [str(row.deal_id) for row in rows if row.status in {"failed", "unknown"} or row.crm_status == "failed"]
    if issues:
        summary += f"\nСделки с ошибками: {', '.join(issues[:20])}"
        if len(issues) > 20:
            summary += f" и ещё {len(issues) - 20}"
    await message.answer(
        summary + f"\n\nДля конкретной сделки: /broadcast_status {run.id} ID_сделки", parse_mode=None,
    )


@router.message(Command("broadcast_status"))
async def broadcast_status(message: Message, command: CommandObject):
    args = (command.args or "").split()
    if len(args) > 2 or any(not item.isascii() or not item.isdecimal() or len(item) > 15 for item in args):
        await message.answer("Используйте /broadcast_status или /broadcast_status НОМЕР_РАССЫЛКИ ID_СДЕЛКИ.")
        return
    ids = list(map(int, args))
    await _show_status(message, message.from_user.id, *ids)
