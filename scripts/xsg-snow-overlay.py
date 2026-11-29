#!/usr/bin/env python3
# ruff: noqa: N999
"""Apply only the event modules and three additive hooks to a server snapshot.

No checkout of the development bot branch, no replacement of server configs.
All anchors and target files are validated before writing anything.
"""

import argparse
import ast
import json
from pathlib import Path


FILES = (
    'app/database/snow_event_models.py',
    'app/services/snow_event.py',
    'app/services/snow_mosaics.py',
    'app/services/snow_planets.py',
    'app/services/snow_mosaic_context.py',
    'app/services/snow_world.py',
    'app/services/snow_world_actions.py',
    'app/services/snow_games.py',
    'app/services/snow_quazar.py',
    'app/services/snow_event_rewards.py',
    'app/services/snow_reminders.py',
    'app/services/snow_reminder_texts.py',
    'app/cabinet/routes/snow_event.py',
    'scripts/xsg-snow-schema.py',
)


def apply(source, target):
    source, target = Path(source).resolve(), Path(target).resolve()
    changes = {}
    for name in FILES:
        content = (source / name).read_text(encoding='utf-8')
        ast.parse(content)
        changes[name] = content
    name = 'app/database/models.py'
    content = (target / name).read_text(encoding='utf-8')
    if 'from app.database.snow_event_models import' not in content:
        content += '\n\nfrom app.database.snow_event_models import (\n    SnowEventConfig, SnowEventDelivery, SnowEventParticipant, SnowEventPreview,\n)\n'
    if '    SnowEventWorld,' not in content:
        content += '\nfrom app.database.snow_event_models import (\n    SnowEventWorld, SnowEventEntitlement, SnowEventAudit,\n)\n'
    changes[name] = content
    name = 'app/cabinet/routes/__init__.py'
    content = (target / name).read_text(encoding='utf-8')
    if 'router.include_router(snow_event_router)' not in content:
        content += '\n\nfrom .snow_event import router as snow_event_router\nrouter.include_router(snow_event_router)\n'
    changes[name] = content
    name = 'app/webserver/unified_app.py'
    content = (target / name).read_text(encoding='utf-8')
    if (
        "name='snow-event-delivery'" not in content
        and 'from app.services.snow_event_rewards import start_worker, stop_worker' not in content
    ):
        anchor = '    app = _create_base_app(lifespan=lifespan)'
        if content.count(anchor) != 1 or 'startup_handlers:' not in content or 'shutdown_handlers:' not in content:
            raise SystemExit(
                'Unsupported API lifespan. Nothing changed; keep the running container and send the version for adaptation.'
            )
        content = content.replace(
            anchor,
            anchor
            + '\n\n    if settings.is_cabinet_enabled():\n        from app.services.snow_event_rewards import start_worker, stop_worker\n        startup_handlers.append(start_worker)\n        shutdown_handlers.append(stop_worker)\n',
            1,
        )
    changes[name] = content
    patches = json.loads((source / 'scripts/xsg-snow-integration.json').read_text(encoding='utf-8'))
    for name, blocks in patches.items():
        content = (target / name).read_text(encoding='utf-8')
        for block in blocks:
            old, new, count = block['old'], block['new'], block['count']
            if content.count(new) == count:
                continue  # already applied, including a repeated installation
            if content.count(old) != count:
                raise SystemExit(
                    f'Unsupported integration anchor in {name}. Nothing changed; running containers preserved.'
                )
            content = content.replace(old, new)
        changes[name] = content
    for content in changes.values():
        ast.parse(content)
    for folder, count in (
        ('niveya', 36),
        ('solaria', 36),
        ('orida', 36),
        ('marena', 36),
        ('lioris', 36),
        ('efiria', 36),
        ('domira', 48),
    ):
        for index in range(count):
            name = f'resources/snow-mosaics/{folder}/{index}.webp'
            changes[name] = (source / name).read_bytes()
    for name, content in changes.items():
        file = target / name
        file.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            file.write_bytes(content)
        else:
            file.write_text(content, encoding='utf-8')
    return tuple(changes)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('source')
    parser.add_argument('target')
    args = parser.parse_args()
    for name in apply(args.source, args.target):
        print(name)
