from datetime import datetime, timezone

from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models import BroadcastDelivery, BroadcastRun
from app.db.session import async_session_maker


async def create_broadcast_run(admin_id, message, body, recipients) -> int | None:
    statement = pg_insert(BroadcastRun).values(
        admin_id=admin_id,
        source_chat_id=message.chat.id,
        source_message_id=message.message_id,
        body=body,
    ).on_conflict_do_nothing(constraint="uq_broadcast_run_source").returning(BroadcastRun.id)
    async with async_session_maker() as session:
        run_id = await session.scalar(statement)
        if run_id is not None:
            await session.execute(insert(BroadcastDelivery), [
                {"run_id": run_id, "tg_id": tg_id, "deal_id": int(deal["ID"]), "status": "pending"}
                for tg_id, deal in recipients.items()
            ])
        await session.commit()
        return run_id


async def record_delivery(run_id: int, tg_id: int, **values) -> None:
    async with async_session_maker() as session:
        await session.execute(
            update(BroadcastDelivery).where(
                BroadcastDelivery.run_id == run_id, BroadcastDelivery.tg_id == tg_id,
            ).values(**values)
        )
        await session.commit()


async def finish_run(run_id: int) -> None:
    async with async_session_maker() as session:
        await session.execute(
            update(BroadcastRun).where(BroadcastRun.id == run_id)
            .values(finished_at=datetime.now(timezone.utc))
        )
        await session.commit()


async def read_broadcast_run(admin_id: int, run_id: int | None = None):
    statement = select(BroadcastRun).where(BroadcastRun.admin_id == admin_id)
    if run_id is not None:
        statement = statement.where(BroadcastRun.id == run_id)
    async with async_session_maker() as session:
        run = await session.scalar(statement.order_by(BroadcastRun.id.desc()).limit(1))
        if run is None:
            return None, []
        rows = await session.scalars(
            select(BroadcastDelivery).where(BroadcastDelivery.run_id == run.id)
            .order_by(BroadcastDelivery.deal_id)
        )
        return run, rows.all()
