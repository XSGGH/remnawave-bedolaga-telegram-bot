"""Isolated integration harness: real SQLAlchemy models, SQLite and FastAPI.

Run with --confcutdir=tests/snow_event. The repository-wide legacy conftest
replaces aiosqlite with a stub; this suite needs an actual database driver.
Unrelated package initializers and external VPN/auth systems are boundary fakes.
"""

import importlib
import os


os.environ.setdefault('BOT_TOKEN', '123456789:test_token_for_local_verification_only')
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest_asyncio
from fastapi import Depends, FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
for name, path in [
    ('app.database', 'app/database'),
    ('app.services', 'app/services'),
    ('app.cabinet', 'app/cabinet'),
    ('app.cabinet.routes', 'app/cabinet/routes'),
    ('app.services.panel_sync', 'app/services/panel_sync'),
]:
    module = types.ModuleType(name)
    module.__path__ = [str(ROOT / path)]
    sys.modules[name] = module

models = importlib.import_module('app.database.models')
echo = types.ModuleType('app.services.grace_access_echo')
echo._plan = AsyncMock(return_value=None)
echo.undo_grace_overlay_echo = AsyncMock(return_value=set())
sys.modules[echo.__name__] = echo
crud = types.ModuleType('app.database.crud.subscription')
crud.reconcile_tariff_traffic_limit = AsyncMock()
sys.modules[crud.__name__] = crud
deps = types.ModuleType('app.cabinet.dependencies')


async def auth(request: Request):
    if not request.headers.get('X-Test-User'):
        raise HTTPException(401)
    return SimpleNamespace(id=int(request.headers['X-Test-User']), status='active')


def require_permission(_permission):
    async def admin(request: Request, user=Depends(auth)):
        if request.headers.get('X-Test-Admin') != 'yes':
            raise HTTPException(403)
        return user

    return admin


async def database(request: Request):
    async with request.app.state.sessions() as db:
        yield db


deps.get_current_cabinet_user = auth
deps.get_current_admin_user = require_permission('admin')
deps.require_permission = require_permission
deps.get_cabinet_db = database
sys.modules[deps.__name__] = deps
routes = importlib.import_module('app.cabinet.routes.snow_event')
service = importlib.import_module('app.services.snow_event')


@pytest_asyncio.fixture
async def env(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/snow.db', connect_args={'timeout': 30})
    tables = [
        models.User.__table__,
        models.Transaction.__table__,
        models.Tariff.__table__,
        models.Subscription.__table__,
        models.TrafficPurchase.__table__,
        models.SnowEventConfig.__table__,
        models.SnowEventParticipant.__table__,
        models.SnowEventPreview.__table__,
        models.SnowEventDelivery.__table__,
        models.SnowEventWorld.__table__,
        models.SnowEventEntitlement.__table__,
        models.SnowEventAudit.__table__,
        models.PromoGroup.__table__,
        models.tariff_promo_groups,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: models.Base.metadata.create_all(c, tables=tables))
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    app = FastAPI()
    app.state.sessions = sessions
    app.include_router(routes.router, prefix='/cabinet')
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test', headers={'X-Test-User': '1', 'X-Test-Admin': 'yes'}
    ) as client:
        yield SimpleNamespace(client=client, sessions=sessions, app=app)
    await engine.dispose()
