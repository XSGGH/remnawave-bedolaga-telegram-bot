"""Transactional adapter for the new mosaic namespace.

Call only from authenticated real/owner-scoped preview routes. The existing
SnowContext.save atomically CAS-updates participant and world, rolling back both
on conflicts. The adapter must never credit a replayed response a second time.
"""

from datetime import UTC, datetime
from pathlib import Path

from app.services import snow_mosaics as domain


def game_clock():
    return datetime.now(UTC).timestamp()


ART_ROOT = Path(__file__).resolve().parents[2] / 'resources' / 'snow-mosaics'
BONUS_ROOT = Path(__file__).resolve().parents[2] / 'data' / 'snow-mosaics'


def documents(ctx):
    player = ctx.progress.setdefault('mosaics', domain.empty_player())
    world = ctx.world.setdefault('mosaics', domain.empty_world())
    if domain.needs_upgrade(world):
        import copy

        archive = 'mosaics_archive_v1' if world.get('version', 1) == 1 else 'mosaics_archive_after_rollback'
        ctx.world.setdefault(archive, copy.deepcopy(world))
        world = ctx.world['mosaics'] = domain.upgrade_world(world)
    return player, world


def state(ctx):
    player, world = documents(ctx)
    result = domain.public_world(world, ctx.row.owner_id if ctx.preview else ctx.row.user_id, ctx.day)
    today = player['days'].get(ctx.day, {})
    attempts = today.get('attempts', [])
    resumable = attempts and not attempts[-1]['finished'] and game_clock() - attempts[-1]['started'] <= 180
    if resumable:
        public = domain.public_attempt(attempts[-1])
        public['elapsed'] = max(0, game_clock() - attempts[-1]['started'])
    else:
        public = None
    result.update(
        personal_days=[
            {'date': day, 'best': value.get('best', 0), 'attempts': len(value.get('attempts', []))}
            for day, value in sorted(player['days'].items())
        ],
        personal_earned=sum(value.get('best', 0) for value in player['days'].values()),
        best=today.get('best', 0),
        attempts_used=len(attempts),
        attempt=public,
        today=ctx.day,
        server_now=ctx.now.isoformat(),
    )
    return result


async def start(ctx):
    ctx.require_access(games=True)
    player, _world = documents(ctx)
    result = domain.start(player, ctx.now, tick=game_clock())
    result['elapsed'] = max(0, game_clock() - player['days'][ctx.day]['attempts'][-1]['started'])
    await ctx.save()
    return result


async def flip(ctx, attempt_id, index, request_id):
    ctx.require_access(games=True)
    player, world = documents(ctx)
    before = player['days'].get(ctx.day, {}).get('best', 0)
    result = domain.flip(
        player,
        world,
        ctx.row.owner_id if ctx.preview else ctx.row.user_id,
        ctx.now,
        attempt_id,
        index,
        request_id,
        tick=game_clock(),
    )
    after = player['days'].get(ctx.day, {}).get('best', 0)
    # Read actual persisted-state difference, not result.earned: replay responses
    # intentionally retain the original display receipt for network recovery.
    delta = after - before
    if delta:
        ctx.progress['balance'] += delta
        ctx.progress['earned'] += delta
        day = ctx.progress['days'].setdefault(ctx.day, {})
        day.update(game=True, game_kind='mosaic-pairs', completed_at=ctx.now.isoformat())
    await ctx.save()
    return result


def tile_path(ctx, mosaic_id, index):
    _player, world = documents(ctx)
    chapter = next((m for m in domain.public_world(world, '', ctx.day)['chapters'] if m['id'] == mosaic_id), None)
    if chapter is None or not chapter['unlocked'] or type(index) is not int or index not in chapter['tiles']:
        raise domain.MosaicError('Фрагмент ещё не открыт.')
    root = ART_ROOT if mosaic_id in {m['id'] for m in domain.MAIN} else BONUS_ROOT
    path = root / mosaic_id / f'{index}.webp'
    if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
        raise domain.MosaicError('Художественный исходник недоступен.')
    return path
