#!/usr/bin/env python3
# ruff: noqa: N999, PLC0415
"""Add only event tables on a customised production branch; never stamp Alembic.

Normal installations can use revision 0132 instead. This compatibility path
does not execute unrelated migrations from a different development branch.
"""

import argparse
import asyncio
import inspect


async def main(check_only):
    from sqlalchemy import inspect as sa_inspect, text

    from app.cabinet.routes.snow_event import router
    from app.database.crud.subscription import reconcile_tariff_traffic_limit
    from app.database.database import engine
    from app.database.models import (
        SnowEventAudit,
        SnowEventConfig,
        SnowEventDelivery,
        SnowEventEntitlement,
        SnowEventParticipant,
        SnowEventPreview,
        SnowEventWorld,
        Subscription,
    )
    from app.services.grace_access_echo import _plan, undo_grace_overlay_echo
    from app.services.subscription_service import SubscriptionService
    from app.database.snow_event_models import SnowEventReminder

    required = ('is_daily_tariff', 'is_daily_paused', 'purchased_traffic_gb', 'traffic_reset_at', 'add_traffic')
    if not all(hasattr(Subscription, name) for name in required):
        raise SystemExit('Subscription model is incompatible; no schema changes were made.')
    functions = (
        reconcile_tariff_traffic_limit,
        _plan,
        undo_grace_overlay_echo,
        SubscriptionService.update_remnawave_user,
    )
    if not all(inspect.iscoroutinefunction(function) for function in functions) or len(router.routes) < 8:
        raise SystemExit('Incompatible subscription helpers or API routes; schema unchanged.')
    tables = [
        model.__table__
        for model in (
            SnowEventConfig,
            SnowEventParticipant,
            SnowEventPreview,
            SnowEventDelivery,
            SnowEventWorld,
            SnowEventEntitlement,
            SnowEventAudit,
        )
    ]
    tables.append(SnowEventReminder.__table__)
    async with engine.begin() as connection:
        await connection.execute(text('SELECT 1'))
        if not check_only:
            for table in tables:
                await connection.run_sync(lambda conn, t=table: t.create(conn, checkfirst=True))
            for table in tables:
                actual = await connection.run_sync(
                    lambda conn, t=table: {c['name'] for c in sa_inspect(conn).get_columns(t.name)}
                )
                if not set(table.columns.keys()).issubset(actual):
                    raise RuntimeError(f'Incompatible event table: {table.name}')
    if not check_only:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            await upgrade_rules(db)
    print(
        'Snow event API compatibility OK'
        if check_only
        else 'Snow event tables ready; existing schema and Alembic revision preserved'
    )
    await engine.dispose()


async def upgrade_rules(db):
    """Upgrade only unpublished rules. Never reprice live user progress silently."""
    from datetime import datetime

    from sqlalchemy import func, select

    from app.database.models import SnowEventConfig, SnowEventParticipant, SnowEventPreview, SnowEventWorld
    from app.services.snow_event import clock, default_config
    from app.services.snow_world import world_empty

    config = await db.get(SnowEventConfig, 1)
    total = int(await db.scalar(select(func.coalesce(func.sum(SnowEventParticipant.earned), 0))) or 0)
    if config and config.data.get('version', 1) < 2:
        if total or clock() >= datetime.fromisoformat(config.data['starts_at']):
            raise RuntimeError(
                'Legacy event already has real progress or has started. Rules unchanged: an explicit economy migration is required.'
            )
        config.data = default_config()
        config.version += 1
        # Preview progress is disposable and belongs to the old game protocol.
        from sqlalchemy import delete

        await db.execute(delete(SnowEventPreview))
    if not config:
        db.add(SnowEventConfig(id=1, version=0, data=default_config()))
    world = await db.get(SnowEventWorld, 1)
    if not world:
        if total:
            raise RuntimeError(
                'Community history is missing for existing real progress. No synthetic milestone dates were created.'
            )
        db.add(SnowEventWorld(id=1, version=0, data=world_empty()))
    await db.commit()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    asyncio.run(main(args.check_only))
