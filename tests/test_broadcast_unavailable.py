import unittest
from unittest.mock import AsyncMock, patch

from app.services import broadcast_service
from app.services.bitrix_stages import STATUS_REVISION, STATUS_UNAVAILABLE
from test_delivery import make_message


class UnavailableBroadcastTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_confirmed_sends_from_targeted_stage_advance(self):
        for selected, status, stage_now, moves in (
            (STATUS_UNAVAILABLE, "accepted", STATUS_UNAVAILABLE, True),
            (STATUS_UNAVAILABLE, "failed", STATUS_UNAVAILABLE, False),
            (STATUS_UNAVAILABLE, "unknown", STATUS_UNAVAILABLE, False),
            (STATUS_UNAVAILABLE, "accepted", "PREPARATION", False),
            (None, "accepted", STATUS_UNAVAILABLE, False),
        ):
            with self.subTest(selected=selected, status=status, stage_now=stage_now):
                deal = {"ID": "51", "STAGE_ID": STATUS_UNAVAILABLE, "CATEGORY_ID": "0"}
                client = broadcast_service.bitrix_client
                accepted = status == "accepted"
                with (
                    patch.object(broadcast_service, "_send_one", AsyncMock(return_value=(status, 55 if accepted else None, None))),
                    patch.object(broadcast_service, "record_delivery", AsyncMock()),
                    patch.object(broadcast_service, "finish_run", AsyncMock()),
                    patch.object(broadcast_service, "BROADCAST_DELAY_SECONDS", 0),
                    patch.object(client, "get_deal", AsyncMock(return_value={"STAGE_ID": stage_now})),
                    patch.object(client, "set_deal_stage", AsyncMock()) as update,
                    patch.object(client, "add_deal_timeline_comment", AsyncMock()) as comment,
                ):
                    await broadcast_service.send_message_broadcast(
                        None, {10001: deal}, run_id=7, source=make_message(text="Тест"),
                        body="Тест", source_stage_id=selected,
                    )
                if moves:
                    update.assert_awaited_once_with(deal_id="51", stage_id=STATUS_REVISION)
                    self.assertIn("Не отвечает", comment.await_args.args[1])
                else:
                    update.assert_not_awaited()
                    if accepted:
                        self.assertNotIn("Не отвечает", comment.await_args.args[1])
