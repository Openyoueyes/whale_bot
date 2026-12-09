import asyncio
from datetime import datetime, timezone
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from aiogram.types import Message

from app.bot.routers.admin import broadcast, dialog
from app.config import BITRIX_FIELD_TG_ID_DEAL
from app.db.session import engine
from app.integrations.bitrix.client import BitrixClient
from app.services import bitrix_service, broadcast_service, dialog_service
from app.services.broadcast_history import create_broadcast_run, read_broadcast_run
from app.services.message_formatters import format_message_for_bitrix


def make_message(message_id=7, **content):
    return Message.model_validate({
        "message_id": message_id,
        "date": datetime.now(timezone.utc),
        "chat": {"id": 1001, "type": "private"},
        "from": {"id": 1001, "is_bot": False, "first_name": "<Иван>"},
        **content,
    })


def sticker_message():
    return make_message(sticker={
        "file_id": "test", "file_unique_id": "test", "type": "regular",
        "width": 64, "height": 64, "is_animated": False, "is_video": False, "emoji": "🐳",
    })


class MessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_sticker_and_other_media_have_a_type(self):
        media = [
            (sticker_message(), "Стикер"),
            (make_message(video_note={
                "file_id": "x", "file_unique_id": "y", "length": 45, "duration": 3,
            }), "Видеокружок"),
            (make_message(location={"latitude": 51, "longitude": 20}), "Геопозиция"),
            (make_message(contact={"first_name": "Иван", "phone_number": "000"}), "Контакт"),
            (make_message(dice={"emoji": "🎲", "value": 2}), "Игровой эмодзи"),
            (make_message(unknown_service_field={"data": "test"}), "unknown_service_field"),
        ]
        for message, label in media:
            with self.subTest(label=label):
                self.assertIn(label, format_message_for_bitrix(message))

    async def test_manager_sees_type_when_telegram_refuses_to_copy(self):
        mocked_bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=999)),
            copy_message=AsyncMock(side_effect=RuntimeError("test rejection")),
        )
        with (
            patch.object(dialog_service, "comment_safe", AsyncMock()) as comment,
            patch.object(dialog_service, "build_deal_card", AsyncMock(return_value=dialog_service.DealCard(deal_id="1"))),
            patch.object(dialog_service, "ADMIN_IDS", [5]),
            patch.object(dialog_service, "GROUP_CHAT_MESSAGES_BOT_ID", 0),
            patch.object(Message, "answer", AsyncMock()),
        ):
            await dialog_service.process_client_message(mocked_bot, sticker_message(), deal={"ID": "1"})
        self.assertIn("Стикер", comment.await_args.args[1])
        self.assertIn("Стикер", mocked_bot.send_message.await_args_list[0].args[1])
        self.assertIn("&lt;Иван&gt;", mocked_bot.send_message.await_args_list[0].args[1])
        self.assertEqual(mocked_bot.copy_message.await_args.kwargs["reply_parameters"].message_id, 999)
        self.assertIn("оригинал", mocked_bot.send_message.await_args_list[1].args[1])

    async def test_manager_sticker_reply_is_sent_and_recorded(self):
        message = sticker_message()
        mocked_bot = SimpleNamespace(copy_message=AsyncMock(return_value=SimpleNamespace(message_id=777)))
        bind = SimpleNamespace(clear=AsyncMock())
        with (
            patch.object(Message, "bot", new=mocked_bot),
            patch.object(Message, "answer", AsyncMock()),
            patch.object(dialog.bitrix_client, "find_deal_for_telegram_user", AsyncMock(return_value={"ID": "9"})),
            patch.object(dialog, "comment_safe", AsyncMock(return_value=True)) as comment,
        ):
            await dialog._send_manager_reply(message, bind, 45, "Ответ")
        mocked_bot.copy_message.assert_awaited_once()
        self.assertIn("Стикер", comment.await_args.args[1])
        self.assertIn("777", comment.await_args.args[1])


class BitrixTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_during_lookup_does_not_create_lead(self):
        with (
            patch.object(bitrix_service.bitrix_client, "list_leads_by_telegram_id", AsyncMock(side_effect=TimeoutError)),
            patch.object(bitrix_service.bitrix_client, "create_lead", AsyncMock()) as create,
        ):
            result = await bitrix_service.sync_user_with_bitrix_on_start(
                bot=None, user_info={"id": 10001}, tag_value="test", is_first_visit=False,
            )
        self.assertEqual(result, (None, None))
        create.assert_not_awaited()

    async def test_lead_creation_uses_one_request(self):
        client = BitrixClient()
        with patch.object(client, "_post", AsyncMock(return_value={"result": 99})) as post:
            await client.create_lead({"id": 10001}, "test")
        self.assertEqual(post.await_args.kwargs["retries"], 0)

    async def test_lookup_skips_duplicates_and_searches_next_page(self):
        client = BitrixClient()
        with patch.object(client, "_post", AsyncMock(side_effect=[
            {"result": [{"ID": "100", "STAGE_ID": "C5:UC_L1OJY6"}], "next": 50},
            {"result": [{"ID": "99", "STAGE_ID": "PREPARATION"}]},
        ])):
            result = await client.find_deal_for_telegram_user(10001)
        self.assertEqual(result["ID"], "99")


class BroadcastTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_manager_sees_only_assigned_deals(self):
        scope = {"scope": "stage", "category_id": 0, "stage_id": "UC_LCP6AD"}
        rows = [
            {"ID": "1", "ASSIGNED_BY_ID": "11", BITRIX_FIELD_TG_ID_DEAL: "101"},
            {"ID": "4", "ASSIGNED_BY_ID": "11", BITRIX_FIELD_TG_ID_DEAL: "101"},
            {"ID": "6", "ASSIGNED_BY_ID": "11", "STAGE_ID": "UC_L1OJY6", BITRIX_FIELD_TG_ID_DEAL: "101"},
            {"ID": "7", "ASSIGNED_BY_ID": "27", BITRIX_FIELD_TG_ID_DEAL: "102"},
        ]
        with (
            patch.object(broadcast, "BROADCAST_MANAGER_MAP", {1001: 11, 1002: 27}),
            patch.object(broadcast, "BROADCAST_ADMIN_IDS", []),
            patch.object(broadcast_service.bitrix_client, "list_deals_for_broadcast", AsyncMock(return_value=rows)) as deals,
        ):
            dmitry, egor = await asyncio.gather(
                broadcast._collect_for_admin(1001, scope), broadcast._collect_for_admin(1002, scope),
            )
            self.assertFalse(broadcast._has_broadcast_access(1003))
        self.assertEqual(dmitry[101]["ID"], "4")
        self.assertEqual(list(egor), [102])
        self.assertEqual({call.kwargs["assigned_by_id"] for call in deals.await_args_list}, {11, 27})

    async def test_broadcast_sends_text_and_entities_directly(self):
        text = "Привет, это Дмитрий 👋\nРоботы и аналитика"
        source = make_message(text=text, entities=[{"type": "bold", "offset": 0, "length": 6}])
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=91)), copy_message=AsyncMock())
        result = await broadcast_service.deliver_broadcast_message(bot, 2001, source, "remove")
        self.assertEqual(result, 91)
        self.assertEqual(bot.send_message.await_args.kwargs["text"], text)
        self.assertEqual(bot.send_message.await_args.kwargs["entities"], source.entities)
        bot.copy_message.assert_not_awaited()

    async def test_preview_rejects_empty_text_and_albums(self):
        self.assertFalse(broadcast_service.is_broadcast_message_supported(make_message(text="\u2060 ")))
        self.assertFalse(broadcast_service.is_broadcast_message_supported(make_message(media_group_id="test", text="Альбом")))
        self.assertTrue(broadcast_service.is_broadcast_message_supported(sticker_message()))

    async def test_unknown_telegram_result_is_not_retried(self):
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=TelegramNetworkError(
            method=SendMessage(chat_id=2001, text="text"), message="timeout",
        )))
        result = await broadcast_service._send_one(bot, 2001, {"ID": "1"}, make_message(text="text"), None, None)
        self.assertEqual(result, ("unknown", None, "TelegramNetworkError"))
        bot.send_message.assert_awaited_once()


@unittest.skipUnless(os.getenv("WHALE_TEST_DATABASE") == "1", "requires a disposable PostgreSQL database")
class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await engine.dispose()

    async def test_concurrent_lead_reservation(self):
        attempts = await asyncio.gather(*[bitrix_service._reserve_lead_attempt(10001) for _ in range(3)])
        self.assertEqual(sorted(attempts), [False, False, True])

    async def test_one_run_and_delivery_results_survive_crm_failure(self):
        source = make_message(message_id=999, text="Привет от Дмитрия\nТекст рассылки")
        recipients = {123: {"ID": "28409"}}
        body = format_message_for_bitrix(source, limit=None)
        runs = await asyncio.gather(*[
            create_broadcast_run(1001, source, body, recipients) for _ in range(2)
        ])
        self.assertEqual(runs.count(None), 1)
        run_id = next(item for item in runs if item is not None)
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=456)))
        with patch.object(broadcast_service.bitrix_client, "add_deal_timeline_comment", AsyncMock(side_effect=TimeoutError)) as crm:
            await broadcast_service.send_message_broadcast(bot, recipients, run_id=run_id, source=source, body=body)
        self.assertIn(source.text, crm.await_args.args[1])
        run, rows = await read_broadcast_run(1001, run_id)
        self.assertIsNotNone(run.finished_at)
        self.assertIn(source.text, run.body)
        self.assertEqual((rows[0].status, rows[0].telegram_message_id, rows[0].crm_status), ("accepted", 456, "failed"))
        self.assertEqual(await read_broadcast_run(1002, run_id), (None, []))

    async def test_dispatcher_requires_confirmation_and_prevents_double_send(self):
        from aiogram import Bot, Dispatcher
        from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup
        from aiogram.types import Update
        from app.bot.routers import setup_routers

        bot = Bot(token="123456:example")
        dispatcher = Dispatcher()
        setup_routers(dispatcher)
        recipients = {2001: {"ID": "28410"}}
        text = "Привет, это Дмитрий 👋\nПодробнее https://example.com/whale"
        update_id = 100

        async def telegram_api(_bot, method, **kwargs):
            if isinstance(method, SendMessage):
                return Message.model_validate({
                    "message_id": 4321, "date": datetime.now(timezone.utc),
                    "chat": {"type": "private", "id": method.chat_id}, "text": method.text,
                })
            if isinstance(method, (EditMessageReplyMarkup, AnswerCallbackQuery)):
                return True
            raise AssertionError(type(method).__name__)

        async def send_message(message_text):
            nonlocal update_id
            update_id += 1
            if message_text.startswith("/"):
                kwargs = {"entities": [{"type": "bot_command", "offset": 0, "length": len(message_text)}]}
            else:
                kwargs = {"link_preview_options": {"url": "https://example.com/whale"}}
            await dispatcher.feed_update(
                bot, Update(update_id=update_id, message=make_message(message_id=update_id, text=message_text, **kwargs)),
            )

        async def click(data):
            nonlocal update_id
            update_id += 1
            await dispatcher.feed_update(bot, Update.model_validate({
                "update_id": update_id,
                "callback_query": {
                    "id": str(update_id), "chat_instance": "device", "data": data,
                    "from": {"id": 1001, "is_bot": False, "first_name": "Менеджер"},
                    "message": make_message(message_id=update_id, text="button").model_dump(mode="json", by_alias=True, exclude_none=True),
                },
            }))

        try:
            with (
                patch.object(bot.session, "make_request", AsyncMock(side_effect=telegram_api)) as telegram,
                patch.object(broadcast, "_collect_for_admin", AsyncMock(return_value=recipients)),
                patch.object(broadcast_service.bitrix_client, "add_deal_timeline_comment", AsyncMock()) as crm,
            ):
                await send_message("/broadcast")
                await click("broadcast_scope:all")
                await click("broadcast_btn:remove")
                await send_message(text)
                state = dispatcher.fsm.get_context(bot=bot, chat_id=1001, user_id=1001)
                nonce = (await state.get_data())["nonce"]
                self.assertEqual(await state.get_state(), broadcast.BroadcastStates.confirming.state)
                crm.assert_not_awaited()
                self.assertFalse(any(
                    request.args[1].chat_id == 2001
                    for request in telegram.await_args_list
                    if isinstance(request.args[1], SendMessage)
                ))
                await asyncio.gather(click(f"broadcast_confirm:{nonce}"), click(f"broadcast_confirm:{nonce}"))
                self.assertEqual([
                    request.args[1].text for request in telegram.await_args_list
                    if isinstance(request.args[1], SendMessage) and request.args[1].chat_id == 2001
                ], [text])
                crm.assert_awaited_once()
                self.assertIn(text, crm.await_args.args[1])
        finally:
            await dispatcher.storage.close()
            await bot.session.close()
