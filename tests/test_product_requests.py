import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.bot.keyboards.products import PRODUCTS
from app.bot.routers.client import prem, products, quiz, robots
from app.integrations.bitrix.client import BitrixClient
from app.services import bitrix_stage_guard, request_service
from app.services.bitrix_stages import STATUS_PRODUCT_REQUEST
from app.services.bitrix_presenter import DealCard


class ProductStageTests(unittest.IsolatedAsyncioTestCase):
    async def test_updates_active_and_refused_sales_deals(self):
        for stage, semantics in [("PREPARATION", "P"), ("LOSE", "F"), ("UC_OMS9IC", "F")]:
            with self.subTest(stage=stage):
                bitrix = SimpleNamespace(
                    find_deal_for_telegram_user=AsyncMock(return_value={
                        "ID": "99", "CATEGORY_ID": "0", "STAGE_ID": stage, "STAGE_SEMANTIC_ID": semantics,
                    }),
                    set_deal_stage=AsyncMock(),
                )
                deal = await bitrix_stage_guard.move_sales_deal_to_product_request(bitrix, 101)
                bitrix.find_deal_for_telegram_user.assert_awaited_once_with(101, category_id=0)
                bitrix.set_deal_stage.assert_awaited_once_with(deal_id="99", stage_id=STATUS_PRODUCT_REQUEST)
                self.assertEqual(deal["STAGE_ID"], STATUS_PRODUCT_REQUEST)

    async def test_won_or_already_recorded_is_preserved(self):
        for stage, semantics in [("WON", "S"), ("CUSTOM_SUCCESS", "S"), (STATUS_PRODUCT_REQUEST, "P")]:
            with self.subTest(stage=stage):
                deal = {"ID": "99", "CATEGORY_ID": "0", "STAGE_ID": stage, "STAGE_SEMANTIC_ID": semantics}
                bitrix = SimpleNamespace(
                    find_deal_for_telegram_user=AsyncMock(return_value=deal), set_deal_stage=AsyncMock(),
                )
                self.assertEqual(await bitrix_stage_guard.move_sales_deal_to_product_request(bitrix, 101), deal)
                bitrix.set_deal_stage.assert_not_awaited()

    async def test_sales_lookup_selects_sales_and_ignores_duplicate(self):
        client = BitrixClient()
        result = {"result": [
            {"ID": "101", "CATEGORY_ID": "5", "STAGE_ID": "C5:NEW"},
            {"ID": "100", "CATEGORY_ID": "0", "STAGE_ID": "UC_L1OJY6"},
            {"ID": "99", "CATEGORY_ID": "0", "STAGE_ID": "LOSE"},
        ]}
        with patch.object(client, "_post", AsyncMock(return_value=result)) as post:
            self.assertEqual((await client.find_deal_for_telegram_user(101, category_id=0))["ID"], "99")
            self.assertEqual(post.await_args.args[1]["filter"]["CATEGORY_ID"], 0)

    async def test_concurrent_contact_cannot_overwrite_product_request(self):
        current = {"ID": "99", "CATEGORY_ID": "0", "STAGE_ID": "LOSE", "STAGE_SEMANTIC_ID": "F"}
        update_started = asyncio.Event()
        permit_update = asyncio.Event()

        async def change_stage(*, deal_id, stage_id):
            update_started.set()
            await permit_update.wait()
            current["STAGE_ID"] = stage_id

        bitrix = SimpleNamespace(
            find_deal_for_telegram_user=AsyncMock(side_effect=lambda *a, **k: current.copy()),
            set_deal_stage=AsyncMock(side_effect=change_stage),
            get_deal=AsyncMock(side_effect=lambda *a: current.copy()),
        )

        request = asyncio.create_task(bitrix_stage_guard.move_sales_deal_to_product_request(bitrix, 101))
        await asyncio.wait_for(update_started.wait(), timeout=1)
        contact = asyncio.create_task(bitrix_stage_guard.move_to_first_touch_if_needed(bitrix, 101))
        permit_update.set()
        await asyncio.gather(request, contact)
        bitrix.set_deal_stage.assert_awaited_once_with(deal_id="99", stage_id=STATUS_PRODUCT_REQUEST)

        moved = await bitrix_stage_guard.set_deal_stage_if_current(
            bitrix, tg_id=101, deal_id="99", expected_stage_id="LOSE", target_stage_id="UC_OMS9IC",
        )
        self.assertFalse(moved)
        self.assertEqual(current["STAGE_ID"], STATUS_PRODUCT_REQUEST)


class ProductRequestHandlerTests(unittest.IsolatedAsyncioTestCase):
    def make_callback(self, key: str):
        return SimpleNamespace(
            data=key, bot=object(), from_user=SimpleNamespace(id=101, full_name="Test", username="test"),
            message=SimpleNamespace(answer=AsyncMock()),
        )

    async def test_all_eight_product_buttons_move_sales_deal(self):
        buttons = [
            (prem, prem.prem_apply, "prem:apply"),
            (robots, robots.robots_ai_apply, "robots:wt_ai:apply"),
            (robots, robots.robots_breakoutgold_apply, "robots:wt_breakoutgold:apply"),
            *[(products, products.product_chosen, product.callback_data) for product in PRODUCTS],
        ]
        for router_module, handler, key in buttons:
            with self.subTest(key=key):
                deal = {"ID": "99", "CATEGORY_ID": "0", "STAGE_ID": "LOSE"}
                with (
                    patch.object(router_module, "safe_callback_answer", AsyncMock()),
                    patch.object(router_module, "safe_edit_text_or_caption", AsyncMock()),
                    patch.object(request_service, "mark_activity", AsyncMock()),
                    patch.object(request_service, "comment_safe", AsyncMock()) as comment,
                    patch.object(request_service, "notify_managers", AsyncMock()),
                    patch.object(request_service.bitrix_client, "find_deal_for_telegram_user", AsyncMock(return_value=deal)),
                    patch.object(request_service.bitrix_client, "set_deal_stage", AsyncMock()) as move,
                ):
                    await handler(self.make_callback(key))
                    move.assert_awaited_once_with(deal_id="99", stage_id=STATUS_PRODUCT_REQUEST)
                    self.assertEqual(comment.await_args.args[0], "99")

    async def test_quiz_choices_use_the_same_sales_deal_for_comment_and_notification(self):
        for choice in ("manual", "robot"):
            with self.subTest(choice=choice):
                callback = self.make_callback(f"quiz:choice:{choice}")
                callback.answer = AsyncMock()
                deal = {"ID": "99", "CATEGORY_ID": "0", "STAGE_ID": "LOSE"}
                with (
                    patch.object(quiz, "_clear_quiz_message", AsyncMock()),
                    patch.object(quiz, "_try_set_choice_once", AsyncMock(return_value=True)),
                    patch.object(quiz, "comment_safe", AsyncMock()) as comment,
                    patch.object(quiz, "send_quiz_choice_notification", AsyncMock()) as notify,
                    patch.object(request_service, "mark_activity", AsyncMock()),
                    patch.object(request_service.bitrix_client, "find_deal_for_telegram_user", AsyncMock(return_value=deal)),
                    patch.object(request_service.bitrix_client, "set_deal_stage", AsyncMock()) as move,
                ):
                    await quiz.quiz_choice(callback)
                    move.assert_awaited_once_with(deal_id="99", stage_id=STATUS_PRODUCT_REQUEST)
                    self.assertEqual(comment.await_args.args[0], "99")
                    self.assertEqual(notify.await_args.kwargs["card"].deal_id, "99")

    async def test_channel_click_does_not_move_deal_before_product_choice(self):
        with (
            patch.object(request_service, "register_product_request", AsyncMock()) as register,
            patch.object(request_service, "load_deal_card", AsyncMock(return_value=DealCard(deal_id="99"))),
            patch.object(request_service, "comment_safe", AsyncMock()),
            patch.object(request_service, "notify_managers", AsyncMock()),
        ):
            await request_service.create_channel_click_request(
                object(), self.make_callback("").from_user, "channel",
            )
            register.assert_not_awaited()
