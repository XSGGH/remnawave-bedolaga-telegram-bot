import importlib.util
import json
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect


ROOT = Path(__file__).resolve().parents[2]


def load(path):
    spec = importlib.util.spec_from_file_location('snow_install_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_is_additive_and_matches_models(tmp_path):
    migration = load(ROOT / 'migrations/alembic/versions/0132_snow_event.py')
    engine = create_engine(f'sqlite:///{tmp_path}/migration.db')
    with engine.begin() as connection:
        migration.op = Operations(MigrationContext.configure(connection))
        connection.exec_driver_sql('CREATE TABLE existing_data (id INTEGER PRIMARY KEY, value TEXT)')
        connection.exec_driver_sql("INSERT INTO existing_data VALUES (1, 'preserved')")
        migration.upgrade()
        migration.upgrade()  # Compatible with an earlier additive server install.
        assert len([t for t in inspect(connection).get_table_names() if t.startswith('snow_event_')]) == 4
        migration.downgrade()
        assert connection.exec_driver_sql('SELECT value FROM existing_data').scalar() == 'preserved'
        assert inspect(connection).get_table_names() == ['existing_data']
    engine.dispose()


def test_overlay_preserves_custom_server_code_and_is_idempotent(tmp_path):
    overlay = load(ROOT / 'scripts/xsg-snow-overlay.py')
    for name, content in {
        'app/database/models.py': 'CUSTOM_SETTING = 42\n',
        'app/cabinet/routes/__init__.py': "CUSTOM_ROUTE = 'keep me'\n",
        'app/webserver/unified_app.py': 'def build():\n    startup_handlers: list = []\n    shutdown_handlers: list = []\n    app = _create_base_app(lifespan=lifespan)\n    custom_hook(app)\n',
    }.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
    for name, blocks in json.loads((ROOT / 'scripts/xsg-snow-integration.json').read_text(encoding='utf-8')).items():
        content = (ROOT / name).read_text(encoding='utf-8')
        for block in reversed(blocks):
            content = content.replace(block['new'], block['old'])
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content + '\nCUSTOM_PRODUCTION_SETTING = 987\n', encoding='utf-8')
    first = overlay.apply(ROOT, tmp_path)
    before = {name: (tmp_path / name).read_bytes() for name in first}
    overlay.apply(ROOT, tmp_path)
    assert all((tmp_path / name).read_bytes() == content for name, content in before.items())
    assert 'CUSTOM_SETTING = 42' in before['app/database/models.py'].decode('utf-8')
    assert "CUSTOM_ROUTE = 'keep me'" in before['app/cabinet/routes/__init__.py'].decode('utf-8')
    assert 'custom_hook(app)' in before['app/webserver/unified_app.py'].decode('utf-8')
    assert not (tmp_path / '.env').exists()
    assert 'CUSTOM_PRODUCTION_SETTING = 987' in before['app/services/pricing_engine.py'].decode('utf-8')


def test_overlay_fails_without_writing_for_unknown_server(tmp_path):
    overlay = load(ROOT / 'scripts/xsg-snow-overlay.py')
    for name in ('app/database/models.py', 'app/cabinet/routes/__init__.py', 'app/webserver/unified_app.py'):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('UNSUPPORTED = True\n', encoding='utf-8')
    with pytest.raises(SystemExit):
        overlay.apply(ROOT, tmp_path)
    assert not (tmp_path / 'app/services/snow_event.py').exists()


def test_world_migration_additive_idempotent_and_protects_entitlements(tmp_path):
    migration = load(ROOT / 'migrations/alembic/versions/0133_snow_world.py')
    engine = create_engine(f'sqlite:///{tmp_path}/world-migration.db')
    with engine.begin() as connection:
        migration.op = Operations(MigrationContext.configure(connection))
        connection.exec_driver_sql('CREATE TABLE existing_users (id INTEGER PRIMARY KEY, balance INTEGER)')
        connection.exec_driver_sql('INSERT INTO existing_users VALUES (1, 12345)')
        migration.upgrade()
        migration.upgrade()
        tables = inspect(connection).get_table_names()
        assert all(name in tables for name in ['snow_event_world', 'snow_event_entitlements', 'snow_event_audit'])
        assert connection.exec_driver_sql('SELECT balance FROM existing_users').scalar() == 12345
        with pytest.raises(RuntimeError, match='cannot be dropped'):
            migration.downgrade()
    engine.dispose()
