"""Drive the two background loops with a temporary store and no upstream."""
import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from serein import model_jobs, work_tasks
from serein.deployment import save_settings
from serein.extensions import pipeline
from test_public_features import settings


def storage_error(code):
    error = sqlite3.OperationalError('synthetic storage failure')
    error.sqlite_errorcode = code
    return error


def three_ticks(monkeypatch, events):
    sleep = asyncio.sleep
    ticks = 0

    async def tick(delay):
        nonlocal ticks
        await sleep(0)  # Give any child started by this tick a turn.
        events.append(delay)
        ticks += 1
        if ticks == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, 'sleep', tick)


@pytest.mark.parametrize('code,fail_after_claim', [
    (sqlite3.SQLITE_BUSY, False), (sqlite3.SQLITE_LOCKED_SHAREDCACHE, True)])
def test_busy_poll_preserves_queue_and_never_replays_claimed_work(settings, monkeypatch, code, fail_after_claim):
    db = settings.database
    task = work_tasks.enqueue(db, 'pipeline', {'include_recent': True})
    poll = work_tasks.poll_work
    events = []

    def poll_once_locked(database):
        events.append('poll')
        if len(events) == 1:
            raise storage_error(code)
        return poll(database)

    async def work(settings, key, arguments):
        state = work_tasks.status(settings.database, key)
        events.append((state['status'], state['run_id']))
        if fail_after_claim:
            raise storage_error(sqlite3.SQLITE_BUSY)
        return {'status': 'processed'}

    three_ticks(monkeypatch, events)
    monkeypatch.setattr(work_tasks, 'poll_work', poll_once_locked)
    monkeypatch.setattr(work_tasks, 'work', work)
    execute = AsyncMock(wraps=work_tasks.execute)
    monkeypatch.setattr(work_tasks, 'execute', execute)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(work_tasks.run(settings))
    assert events == ['poll', .5, 'poll', ('running', task['run_id']), .5, 'poll', .5]
    execute.assert_awaited_once()
    assert work_tasks.status(db, 'pipeline')['status'] == ('failed' if fail_after_claim else 'completed')


@pytest.mark.parametrize('code', [sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY_SNAPSHOT])
def test_busy_settings_read_keeps_the_running_event_task(settings, monkeypatch, code):
    save_settings(settings.database, {
        'models': [{'id': 'stub', 'model': 'synthetic', 'base_url': 'https://synthetic.invalid/v1'}],
        'assignments': {role: 'stub' for role in pipeline.ROLES}})
    app = SimpleNamespace(settings=settings, enabled_extensions={'narrative_revision'})
    read = model_jobs.read_settings
    events = []

    def read_once_locked(database):
        events.append('read')
        if events.count('read') == 2:
            raise storage_error(code)
        return read(database)

    async def in_flight(database):
        events.append('start')
        try:
            await asyncio.Future()
        finally:
            events.append('stop')

    three_ticks(monkeypatch, events)
    monkeypatch.setattr(model_jobs, 'read_settings', read_once_locked)
    monkeypatch.setattr(pipeline, 'scheduled_advance', in_flight)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(model_jobs.run(app))
    assert events == ['read', 'start', 5, 'read', 5, 'read', 5, 'stop']


@pytest.mark.parametrize('loop', [work_tasks, model_jobs])
@pytest.mark.parametrize('code', [sqlite3.SQLITE_IOERR_READ, None])
def test_permanent_or_uncoded_storage_errors_propagate(settings, monkeypatch, loop, code):
    error = storage_error(code) if code else sqlite3.OperationalError('database is locked')

    def fail(database):
        raise error

    monkeypatch.setattr(asyncio, 'sleep', AsyncMock(side_effect=AssertionError('unexpected retry')))
    monkeypatch.setattr(loop, 'poll_work' if loop is work_tasks else 'read_settings', fail)
    argument = settings if loop is work_tasks else SimpleNamespace(settings=settings)
    with pytest.raises(sqlite3.OperationalError) as caught:
        asyncio.run(loop.run(argument))
    assert caught.value is error
