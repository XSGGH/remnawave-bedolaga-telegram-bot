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
        SnowEventConfig,
        SnowEventDelivery,
        SnowEventParticipant,
        SnowEventPreview,
        Subscription,
    )
    from app.services.grace_access_echo import _plan, undo_grace_overlay_echo
    from app.services.subscription_service import SubscriptionService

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
    tables = [model.__table__ for model in (SnowEventConfig, SnowEventParticipant, SnowEventPreview, SnowEventDelivery)]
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
    print(
        'Snow event API compatibility OK'
        if check_only
        else 'Snow event tables ready; existing schema and Alembic revision preserved'
    )
    await engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    asyncio.run(main(args.check_only))
