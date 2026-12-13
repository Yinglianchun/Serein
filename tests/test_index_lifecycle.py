"""Lifecycle contracts through the HTTP writers and the real index worker.

Every database is synthetic and every embedding is produced by an offline stub.
"""
from contextlib import closing
from dataclasses import replace
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
import httpx
from fastapi.testclient import TestClient

from serein.api.http import create_app
from serein.api.mcp import create_server
from serein.application import Application
from serein.bootstrap import initialize
from serein.config import Settings
from serein.configured_models import effective_settings
from serein.core.reader import Reader
from serein.core.store import Store
from serein.deployment import save_settings
from serein.recall.entities import rebuild_entities
from serein.recall.index import Search, build_index, refresh_index, REMOVED_TABLE
from serein.recall.index_safety import IndexBlocked, index_status
from serein.recall.lifecycle import _clear_cache, reconcile_deleted
from serein.recall.passages import fill_passages
from serein.recall.vectors import fill_vectors
from serein.recall.worker import update_pending


TABLES = {
    'documents': 'id', 'terms': 'id', 'vectors': 'id',
    'passages': 'document_id', 'passage_owners': 'document_id',
    'entity_observations': 'document_id',
}
BODY = ('Synthetic lifecycle appointment. ' * 24).strip()
SOURCE = '\u300aSyntheticProject\u300b original appointment evidence.'


class Embeddings:
    dimension = 2

    def __init__(self, model='synthetic'):
        self.profile = dict(model=model, provider_host='synthetic.invalid',
                            document_instruction='', query_instruction='', max_chars=6000)
        self.inputs = []

    def documents(self, texts):
        self.inputs.extend(texts)
        return [[1, 0] for _ in texts]


def configure_index(settings, embeddings):
    with closing(sqlite3.connect(settings.index)) as conn, conn:
        conn.executemany('INSERT INTO settings VALUES (?,?)', [
            ('embedding_profile', json.dumps(embeddings.profile)), ('embedding_dimension', '2')])


def counts(index, key):
    with closing(sqlite3.connect(index)) as conn:
        return {table: conn.execute(f'SELECT count(*) FROM {table} WHERE {column}=?', (key,)).fetchone()[0]
                for table, column in TABLES.items()}


def assert_indexed(index, key):
    assert all(value > 0 for value in counts(index, key).values())


def post(client, path, body):
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def scene_status(client, key, status, **options):
    current = post(client, '/v1/tools/call', {'name': 'read_memory', 'arguments': {
        'memory_type': 'scene', 'memory_id': key}})['result']
    return post(client, '/v1/tools/call', {'name': 'set_scene_status', 'arguments': {
        'scene_id': key, 'expected_updated_at': current['metadata']['updated_at'],
        'status': status, **options}})['result']


def event_status(client, key, status):
    return post(client, '/api/fact-events/status', {'item_id': key, 'status': status})


def lookup(client, method='lexical'):
    return post(client, '/v1/recall', {'query': 'lifecycle', 'method': method,
                'mode': 'lookup', 'limit': 100, 'use_passages': True})


def edit_event(settings, key):
    with Reader(settings.database) as reader:
        current = reader.read(key)['document']
    server = create_server(Application(settings))
    result = asyncio.run(server.call_tool('edit_event', {
        'event_id': key, 'expected_updated_at': current['updated_at'],
        'content': BODY + 'Corrected appointment.'}))
    if isinstance(result, tuple):
        result = result[1] if result[1] is not None else result[0]
    return result if isinstance(result, dict) else json.loads(result[0].text)


def assert_visibility(settings, embeddings, key, *, surface, lookup):
    with Search(settings.database, settings.index) as search:
        for vector in (False, True):
            options = {'query_embedding': dict(query='lifecycle', profile=embeddings.profile,
                                               embedding=[1, 0]), 'min_cosine': .5,
                       'use_passages': True} if vector else {}
            for mode, expected in [('surface', surface), ('lookup', lookup)]:
                result = search.search('lifecycle', mode=mode, limit=100, **options)
                assert (key in {item['id'] for item in result['items']}) is expected


def rebuilt(settings, embeddings, target):
    fresh = replace(settings, index=target)
    build_index(fresh.database, fresh.index)
    configure_index(fresh, embeddings)
    fill_vectors(fresh, client=embeddings)
    fill_passages(fresh, client=embeddings)
    rebuild_entities(fresh)
    return fresh


def snapshot(index):
    with closing(sqlite3.connect(index)) as conn:
        return {table: sorted(conn.execute(f'SELECT * FROM {table}').fetchall()) for table in TABLES}


@pytest.fixture
def runtime(tmp_path):
    settings = Settings(tmp_path/'canonical.db', tmp_path/'index.sqlite', writable=True,
                        recall={'passages_enabled': True})
    initialize(settings)
    save_settings(settings.database, {'pipeline': {'auto_enabled': False}})
    embeddings = Embeddings()
    configure_index(settings, embeddings)
    # A request-only client deliberately does not start background services.
    client = TestClient(create_app(settings, token='synthetic', live=True),
                        headers={'Authorization': 'Bearer synthetic'})
    event = post(client, '/api/fact-events/batch', {'items': [{
        'type': 'event', 'title': 'Synthetic lifecycle event', 'body': BODY,
        'recallable': True, 'source_refs': [{'source_system': 'synthetic',
            'session_id': 'event-session', 'message_id': '1', 'role': 'user',
            'content': SOURCE, 'created_at': '2026-01-01T00:00:00Z',
            'binding_method': 'explicit'}]}]})['items'][0]['item_id']
    post(client, '/v1/tools/call', {'name': 'write_scene', 'arguments': {
        'content': BODY, 'title': 'Synthetic lifecycle scene', 'cues': ['lifecycle'],
        'evidence_refs': [{'source_system': 'synthetic', 'session_id': 'scene-session',
                          'message_id': '2', 'role': 'user', 'content': SOURCE,
                          'created_at': '2026-01-01T00:00:00Z', 'binding_method': 'explicit'}]}})
    with Store(settings.database, read_only=True) as store:
        scene = store.conn.execute("SELECT id FROM documents WHERE kind='scene'").fetchone()[0]
    assert update_pending(settings, client=embeddings)['status'] == 'updated'
    assert_indexed(settings.index, event)
    assert_indexed(settings.index, scene)
    yield settings, client, embeddings, event, scene
    client.close()
    _clear_cache()


def test_replacement_retains_explicit_lexical_vector_and_historical_reads(runtime, tmp_path):
    settings, client, embeddings, event, scene = runtime
    successor = edit_event(settings, event)['event_id']
    assert update_pending(settings, client=embeddings)['status'] == 'updated'
    assert_indexed(settings.index, event)
    assert_indexed(settings.index, successor)
    assert_visibility(settings, embeddings, event, surface=False, lookup=True)
    assert_visibility(settings, embeddings, successor, surface=True, lookup=True)
    with Reader(settings.database) as reader:
        previous = reader.read(event, with_evidence=True)
        historical = reader.read(event, revision=1)
    assert previous['status'] == 'superseded' and previous['readable']
    assert previous['document']['body_md'] == historical['document']['body_md'] == BODY
    assert previous['evidence'][0]['content'] == SOURCE
    assert {'event:' + event, 'event:' + successor} <= set(lookup(client)['selected_refs'])
    fresh = rebuilt(settings, embeddings, tmp_path/'rebuilt.sqlite')
    assert snapshot(settings.index) == snapshot(fresh.index)


def test_model_switch_explicit_reprepare_reconciles_cached_lifecycle_state(runtime, monkeypatch):
    settings, client, embeddings, event, scene = runtime
    from serein.recall import embedding_pacing
    clock = [0.0]
    monkeypatch.setattr(embedding_pacing, '_pacers', {})
    monkeypatch.setattr(embedding_pacing, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(embedding_pacing, 'sleep', lambda delay: clock.__setitem__(0, clock[0] + delay))
    requests = []
    calls = []
    original_init = httpx.Client.__init__

    def respond(request):
        assert request.url.host == 'synthetic.invalid'
        assert request.url.path == '/v1/embeddings'
        payload = json.loads(request.content)
        texts = payload['input']
        texts = texts if isinstance(texts, list) else [texts]
        requests.extend(texts)
        calls.append((clock[0], isinstance(payload['input'], list)))
        return httpx.Response(200, json={'model': payload['model'], 'data': [
            {'index': i, 'embedding': [1, 0]} for i in range(len(texts))]})

    def offline_init(self, *args, **kwargs):
        kwargs.setdefault('transport', httpx.MockTransport(respond))
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, '__init__', offline_init)
    response = client.patch('/v1/settings', json={'models': [
        {'id': name, 'label': name, 'model': name, 'protocol': 'openai',
         'base_url': 'https://synthetic.invalid/v1'} for name in ('model-a', 'model-b')],
        'assignments': {'reranker': 'model-b'}, 'recall': {'embedding_min_interval_ms': 1500}})
    assert response.status_code == 200, response.text
    indexes = []
    for name in ('model-a', 'model-b'):
        response = client.patch('/v1/settings', json={'assignments': {'embedding': name}})
        assert response.status_code == 200, response.text
        assert post(client, '/v1/settings/prepare-memory', {})['status'] == 'ready'
        selected = effective_settings(settings)
        indexes.append(selected.index)
        assert_indexed(selected.index, event)
        assert_indexed(selected.index, scene)
        update_pending(settings)
    assert indexes[0] != indexes[1]
    assert len(calls) > 4 and any(is_batch for _, is_batch in calls)
    assert all(b[0] - a[0] >= 1.5 for a,b in zip(calls, calls[1:]))

    def select(name):
        response = client.patch('/v1/settings', json={'assignments': {'embedding': name}})
        assert response.status_code == 200, response.text
        return effective_settings(settings)

    # Exercise each lifecycle through a selected model while its predecessor
    # cache is inactive. These observations also reproduce issue #88's gap.
    successor = edit_event(settings, event)['event_id']
    update_pending(settings)
    event_status(client, successor, 'archived')
    scene_status(client, scene, 'archived')
    update_pending(settings)
    current = effective_settings(settings)
    model_b = Embeddings('model-b')
    model_b.profile['max_chars'] = 12000
    assert_visibility(current, model_b, event, surface=False, lookup=True)
    assert_visibility(current, model_b, successor, surface=False, lookup=True)
    assert_visibility(current, model_b, scene, surface=False, lookup=True)
    event_status(client, successor, 'active')
    scene_status(client, scene, 'active', restore_surface=True)
    update_pending(settings)
    assert_visibility(current, model_b, successor, surface=True, lookup=True)
    assert_visibility(current, model_b, scene, surface=True, lookup=True)

    # Switching a cached model and explicit preparation are distinct entry
    # points. Do not assert that the former must stay stale: it is the known gap.
    selected = select('model-a')
    assert update_pending(settings)['updated'] == 0
    assert post(client, '/v1/settings/prepare-memory', {})['status'] == 'ready'
    model_a = Embeddings('model-a')
    model_a.profile['max_chars'] = 12000
    assert_visibility(selected, model_a, event, surface=False, lookup=True)
    assert_visibility(selected, model_a, successor, surface=True, lookup=True)
    assert_visibility(selected, model_a, scene, surface=True, lookup=True)
    for method in ('lexical', 'semantic'):
        assert {'event:' + event, 'event:' + successor} <= set(lookup(client, method)['selected_refs'])

    select('model-b')
    backup = settings.database.with_name('before-delete.sqlite')
    with closing(sqlite3.connect(settings.database)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
    post(client, '/api/fact-events/delete', {'item_id': successor})
    scene_status(client, scene, 'deleted')
    before = len(requests)
    assert update_pending(settings)['status'] == 'updated'
    assert len(requests) == before
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM index_outbox').fetchone()[0] == 0
    for key in (event, successor, scene):
        assert counts(indexes[1], key) == dict.fromkeys(TABLES, 0)
    selected = select('model-a')
    assert update_pending(settings)['updated'] == 0
    # Canonical access remains fail closed even if an old artifact retains rows.
    for key in (event, successor, scene):
        assert_visibility(selected, model_a, key, surface=False, lookup=False)
        for method in ('lexical', 'semantic'):
            assert ('event:' + key) not in lookup(client, method)['selected_refs']
            assert ('scene:' + key) not in lookup(client, method)['selected_refs']
    # Actual HTTP recall, with an empty outbox, must clean the selected stale
    # artifact automatically. Explicit preparation is no longer needed here.
    for index in indexes:
        for key in (event, successor, scene):
            assert counts(index, key) == dict.fromkeys(TABLES, 0)

    # Simulate a supported offline database-backup rollback, including an empty
    # outbox. The deletion evidence lives in the index and survives a restart.
    with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(settings.database)) as target:
        source.backup(target)
    select('model-a')
    state = client.get('/v1/settings').json()
    assert not state['memory_ready'] and state['memory_status']['stage'] == 'index_lifecycle'
    before = len(requests)
    response = client.post('/v1/recall', json={'query': 'lifecycle', 'method': 'semantic', 'mode': 'lookup'})
    assert response.status_code == 400 and 'Restored memories' in response.text
    assert len(requests) == before
    _clear_cache()
    response = client.post('/v1/recall', json={'query': 'lifecycle', 'method': 'lexical', 'mode': 'lookup'})
    assert response.status_code == 400 and 'Restored memories' in response.text
    # The existing explicit preparation rehydrates the restored memories; no
    # permanent tombstone blacklist or provider retry is introduced by recall.
    assert post(client, '/v1/settings/prepare-memory', {})['status'] == 'ready'
    assert client.get('/v1/settings').json()['memory_ready']
    for method in ('lexical', 'semantic'):
        assert {'event:' + event, 'event:' + successor, 'scene:' + scene} <= set(lookup(client, method)['selected_refs'])
    for key in (event, successor, scene):
        assert_indexed(indexes[0], key)


@pytest.mark.parametrize('kind', ['event', 'scene'])
def test_archive_and_explicit_restore_keep_lookup_and_rebuild_parity(runtime, tmp_path, kind):
    settings, client, embeddings, event, scene = runtime
    key = event if kind == 'event' else scene
    change = event_status if kind == 'event' else scene_status
    change(client, key, 'archived')
    update_pending(settings, client=embeddings)
    assert_indexed(settings.index, key)
    assert_visibility(settings, embeddings, key, surface=False, lookup=True)
    fresh = rebuilt(settings, embeddings, tmp_path/'archived.sqlite')
    assert snapshot(settings.index) == snapshot(fresh.index)
    change(client, key, 'active', **({'restore_surface': True} if kind == 'scene' else {}))
    update_pending(settings, client=embeddings)
    assert_indexed(settings.index, key)
    assert_visibility(settings, embeddings, key, surface=True, lookup=True)
    fresh = rebuilt(settings, embeddings, tmp_path/'restored.sqlite')
    assert snapshot(settings.index) == snapshot(fresh.index)


@pytest.mark.parametrize('kind', ['event', 'scene'])
def test_deleted_owners_are_removed_from_all_six_tables_and_cannot_restore(runtime, tmp_path, kind):
    settings, client, embeddings, event, scene = runtime
    key = event if kind == 'event' else scene
    if kind == 'event':
        successor = edit_event(settings, event)['event_id']
        update_pending(settings, client=embeddings)
        assert_indexed(settings.index, successor)
        post(client, '/api/fact-events/delete', {'item_id': successor})
        deleted = [key, successor]
    else:
        scene_status(client, key, 'deleted')
        deleted = [key]
    # A stale index never exposes deleted bodies, even before its queue is drained.
    for key in deleted:
        assert_visibility(settings, embeddings, key, surface=False, lookup=False)
        assert (kind + ':' + key) not in lookup(client)['selected_refs']
    # An older partial/manual cleanup may already have lost the document row.
    # The real worker must still remove vectors, passages and entity observations.
    with closing(sqlite3.connect(settings.index)) as conn, conn:
        conn.execute('DELETE FROM documents WHERE id=?', (deleted[0],))
    before = len(embeddings.inputs)
    update_pending(settings, client=embeddings)
    assert len(embeddings.inputs) == before
    for key in deleted:
        assert counts(settings.index, key) == dict.fromkeys(TABLES, 0)
        with Reader(settings.database) as reader:
            assert not reader.read(key, revision=1)['readable']
    if kind == 'event':
        response = client.post('/api/fact-events/status', json={'item_id': key, 'status': 'active'})
        assert response.status_code == 400
    else:
        result = post(client, '/v1/tools/call', {'name': 'set_scene_status', 'arguments': {
            'scene_id': key, 'expected_updated_at': 'synthetic', 'status': 'active',
            'restore_surface': True}})['result']
        assert result['status'] == 'not_found'
    fresh = rebuilt(settings, embeddings, tmp_path/'deleted.sqlite')
    assert snapshot(settings.index) == snapshot(fresh.index)


def test_index_failure_keeps_lifecycle_work_pending_for_explicit_recovery(runtime):
    settings, client, embeddings, event, scene = runtime
    scene_status(client, scene, 'deleted')
    event_status(client, event, 'archived')
    with Store(settings.database, read_only=True) as store:
        committed = {key: store.read(key) for key in (event, scene)}
        pending = [tuple(row) for row in store.conn.execute('SELECT * FROM index_outbox')]
    original = embeddings.documents

    def unavailable(_texts):
        raise ValueError('Synthetic definite embedding failure')

    embeddings.documents = unavailable
    with pytest.raises(IndexBlocked):
        update_pending(settings, client=embeddings)
    state = index_status(settings.database)
    assert state['status'] == 'paused'
    assert counts(settings.index, scene) == dict.fromkeys(TABLES, 0)
    with Store(settings.database, read_only=True) as store:
        assert [tuple(row) for row in store.conn.execute('SELECT * FROM index_outbox')] == pending
        assert {key: store.read(key) for key in (event, scene)} == committed
    assert client.post('/v1/settings/resume-index', json={}).status_code == 400
    post(client, '/v1/settings/resume-index', {
        'confirm': 'RESUME_INDEX_EMBEDDING', 'recovery_token': state['recovery_token']})
    embeddings.documents = original
    assert update_pending(settings, client=embeddings)['status'] == 'updated'
    assert index_status(settings.database)['pending'] == 0
    assert_indexed(settings.index, event)
    assert_visibility(settings, embeddings, event, surface=False, lookup=True)
    assert_visibility(settings, embeddings, scene, surface=False, lookup=False)
    with Store(settings.database, read_only=True) as store:
        assert {key: store.read(key) for key in (event, scene)} == committed


def test_reconciliation_uses_current_state_not_absence_or_historical_tombstones(runtime):
    settings, client, embeddings, event, scene = runtime
    with Store(settings.database) as store:
        for key, lifecycle in [('live', 'active'), ('archived', 'archived'), ('old', 'superseded')]:
            store.create(key, 'event', 'Synthetic lifecycle', BODY, lifecycle=lifecycle)
        # Restoring a backup/future explicit restore can retain historical
        # tombstone metadata; a live current row always takes precedence.
        store.conn.execute("INSERT INTO deletions VALUES ('live','synthetic','{}')")
        store.record_deletion('gone', 'synthetic', {})
    refresh_index(settings.database, settings.index, ['live', 'archived', 'old'])
    with closing(sqlite3.connect(settings.index)) as conn, conn:
        for key in ('unknown', 'gone'):
            conn.execute('INSERT INTO documents VALUES (?,?,?)', (key, 'event', 'synthetic'))
            conn.execute('INSERT INTO terms VALUES (?,?,?)', (key, 'synthetic', 'lifecycle'))
            conn.execute('INSERT INTO vectors VALUES (?,?,?)', (key, '[1,0]', 2))
    post(client, '/api/fact-events/delete', {'item_id': event})
    assert reconcile_deleted(settings)['removed'] == 2
    for key in (event, 'gone'):
        assert counts(settings.index, key) == dict.fromkeys(TABLES, 0)
    for key in ('live', 'archived', 'old', 'unknown'):
        assert counts(settings.index, key)['documents'] == 1
    assert {'event:live', 'event:archived', 'event:old'} <= set(lookup(client)['selected_refs'])


def test_unchanged_recalls_skip_scans_and_read_only_service_never_cleans(runtime, monkeypatch):
    from serein.recall import lifecycle
    settings, client, embeddings, event, scene = runtime
    post(client, '/api/fact-events/delete', {'item_id': event})
    before = counts(settings.index, event)
    readonly = replace(settings, writable=False)
    assert reconcile_deleted(readonly)['removed'] == 0
    assert counts(settings.index, event) == before
    assert reconcile_deleted(settings)['removed'] == 1
    # One additional pass observes the index's own committed maintenance write.
    reconcile_deleted(settings)
    calls = []
    original = lifecycle._reconcile

    def scan(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(lifecycle, '_reconcile', scan)
    for _ in range(4):
        assert ('event:' + event) not in lookup(client)['selected_refs']
        assert reconcile_deleted(settings) == {'removed': 0, 'checked': False}
    assert not calls
    scene_status(client, scene, 'deleted')
    assert reconcile_deleted(settings)['removed'] == 1 and len(calls) == 1


def test_cleanup_failure_rolls_back_all_tables_and_restoration_evidence(runtime):
    settings, client, embeddings, event, scene = runtime
    post(client, '/api/fact-events/delete', {'item_id': event})
    before = counts(settings.index, event)
    with closing(sqlite3.connect(settings.index)) as conn, conn:
        conn.execute("CREATE TRIGGER synthetic_failure BEFORE DELETE ON vectors "
                     "BEGIN SELECT RAISE(ABORT,'synthetic rollback'); END")
    with pytest.raises(sqlite3.IntegrityError, match='synthetic rollback'):
        reconcile_deleted(settings)
    assert counts(settings.index, event) == before
    with closing(sqlite3.connect(settings.index)) as conn, conn:
        assert not conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (REMOVED_TABLE,)).fetchone()
        conn.execute('DROP TRIGGER synthetic_failure')
    assert reconcile_deleted(settings)['removed'] == 1
    assert counts(settings.index, event) == dict.fromkeys(TABLES, 0)


def test_process_crash_recovers_hot_journal_without_partial_cleanup(runtime):
    settings, client, embeddings, event, scene = runtime
    post(client, '/api/fact-events/delete', {'item_id': event})
    before = counts(settings.index, event)
    script = '''
import os, sqlite3, sys
from pathlib import Path
from serein.config import Settings
from serein.recall.lifecycle import reconcile_deleted
connect = sqlite3.connect
def instrument(*args, **kwargs):
    conn = connect(*args, **kwargs)
    conn.execute('PRAGMA cache_size=1')
    conn.set_trace_callback(lambda sql: os._exit(19) if sql.startswith('DELETE FROM vectors') else None)
    return conn
sqlite3.connect = instrument
reconcile_deleted(Settings(Path(sys.argv[1]), Path(sys.argv[2]), writable=True))
'''
    # Only this public checkout's src is imported; the child accesses the two
    # synthetic paths supplied explicitly below and never loads deployment config.
    environment = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1]/'src')}
    result = subprocess.run([sys.executable, '-c', script, str(settings.database), str(settings.index)],
                            env=environment, capture_output=True, timeout=20)
    assert result.returncode == 19, result.stderr.decode(errors='replace')
    journal = Path(str(settings.index) + '-journal')
    assert journal.read_bytes()[:8] == bytes.fromhex('d9d505f920a163d7')
    # Read-only Search cannot repair a hot journal itself. The maintenance
    # connection must recover it, then atomically finish the complete cleanup.
    assert reconcile_deleted(settings)['removed'] == 1
    assert counts(settings.index, event) == dict.fromkeys(TABLES, 0)
    assert all(value > 0 for value in before.values())


def test_concurrent_restore_is_not_cached_as_a_complete_index(runtime, monkeypatch):
    from serein.recall import lifecycle
    settings, client, embeddings, event, scene = runtime
    with Store(settings.database) as store:
        store.conn.execute('PRAGMA journal_mode=WAL')
    post(client, '/api/fact-events/delete', {'item_id': event})
    observed, release = threading.Event(), threading.Event()
    original = lifecycle.confirmed_deleted

    def pause(store):
        result = original(store)
        observed.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(lifecycle, 'confirmed_deleted', pause)
    errors = []

    def clean():
        try:
            reconcile_deleted(settings)
        except ValueError as error:
            errors.append(str(error))

    thread = threading.Thread(target=clean)
    thread.start()
    assert observed.wait(10)
    try:
        with Store(settings.database) as store:
            store.conn.execute("UPDATE documents SET lifecycle='active' WHERE id=?", (event,))
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    assert errors and 'Memory changed' in errors[0]
    monkeypatch.setattr(lifecycle, 'confirmed_deleted', original)
    with pytest.raises(ValueError, match='Restored memories'):
        reconcile_deleted(settings)


def test_actual_public_mcp_recall_cleans_without_embedding_calls(runtime):
    settings, client, embeddings, event, scene = runtime
    post(client, '/api/fact-events/delete', {'item_id': event})
    assert_indexed(settings.index, event)
    before = len(embeddings.inputs)
    server = create_server(Application(settings))
    asyncio.run(server.call_tool('recall_memory', {
        'query': 'lifecycle', 'method': 'lexical', 'mode': 'lookup'}))
    assert counts(settings.index, event) == dict.fromkeys(TABLES, 0)
    assert_indexed(settings.index, scene)
    assert len(embeddings.inputs) == before


def test_restored_partial_index_requires_vectors_or_complete_passages(runtime):
    settings, client, embeddings, event, scene = runtime
    post(client, '/api/fact-events/delete', {'item_id': event})
    update_pending(settings, client=embeddings)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE documents SET lifecycle='active' WHERE id=?", (event,))
    # A stamp-correct lexical row is not proof of restored semantic coverage.
    refresh_index(settings.database, settings.index, [event])
    semantic = replace(settings, embedding={'endpoint': 'https://synthetic.invalid/v1/embeddings'})
    with pytest.raises(ValueError, match='Restored memories'):
        reconcile_deleted(semantic)
    fill_passages(settings, client=embeddings, document_ids=[event])
    assert counts(settings.index, event)['vectors'] == 0
    assert reconcile_deleted(semantic)['removed'] == 0
    assert_visibility(settings, embeddings, event, surface=True, lookup=True)
    with closing(sqlite3.connect(settings.index)) as conn, conn:
        conn.execute('UPDATE passages SET embedding=NULL WHERE document_id=? AND ordinal=0', (event,))
    with pytest.raises(ValueError, match='Restored memories'):
        reconcile_deleted(semantic)
    # A future explicit restore that queues the document can also recover via
    # the existing worker, without retaining a permanent deletion blacklist.
    with Store(settings.database) as store:
        store.conn.execute('INSERT INTO index_outbox(document_id) VALUES (?)', (event,))
    update_pending(settings, client=embeddings)
    reconcile_deleted(semantic)


def test_replacing_the_index_invalidates_a_warm_cleanup_cache(runtime):
    settings, client, embeddings, event, scene = runtime
    backup = settings.index.with_name('old-index.sqlite')
    with closing(sqlite3.connect(settings.index)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
    post(client, '/api/fact-events/delete', {'item_id': event})
    reconcile_deleted(settings)
    reconcile_deleted(settings)
    assert reconcile_deleted(settings)['checked'] is False
    # Restore the old artifact through SQLite while canonical state is unchanged.
    with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(settings.index)) as target:
        source.backup(target)
    assert_indexed(settings.index, event)
    assert reconcile_deleted(settings)['removed'] == 1
    assert counts(settings.index, event) == dict.fromkeys(TABLES, 0)


def test_application_shutdown_releases_monitor_file_handles(runtime):
    from serein.lifecycle import lifespan
    settings, client, embeddings, event, scene = runtime
    reconcile_deleted(settings)
    reconcile_deleted(settings)
    assert reconcile_deleted(settings)['checked'] is False
    application = SimpleNamespace(settings=replace(settings, writable=False),
                                  contributions=SimpleNamespace(jobs={}))

    async def stop():
        async with lifespan(application):
            pass

    asyncio.run(stop())
    moved = settings.index.with_name('closed-index.sqlite')
    settings.index.rename(moved)
    moved.rename(settings.index)
    assert reconcile_deleted(settings)['checked'] is True


def test_prepare_memory_reuses_only_compatible_index_when_requested(runtime, monkeypatch):
    settings, client, _, event, scene = runtime
    dimension = 2
    original_init = httpx.Client.__init__

    def respond(request):
        assert request.url.host == 'synthetic.invalid'
        payload = json.loads(request.content)
        texts = payload['input']
        texts = texts if isinstance(texts, list) else [texts]
        return httpx.Response(200, json={'model': payload['model'], 'data': [
            {'index': i, 'embedding': [1] + [0] * (dimension - 1)} for i, _ in enumerate(texts)]})

    def offline_init(self, *args, **kwargs):
        kwargs.setdefault('transport', httpx.MockTransport(respond))
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, '__init__', offline_init)
    models = [{'id': alias, 'label': alias, 'model': upstream, 'protocol': 'openai',
               'base_url': 'https://synthetic.invalid/v1'}
              for alias, upstream in [('original', 'one'), ('same-a', 'one'), ('same-b', 'one'),
                                      ('different', 'two'), ('different-size', 'one')]]
    assert client.patch('/v1/settings', json={'models': models, 'assignments': {
        'embedding': 'original', 'reranker': 'original'}}).is_success
    old = post(client, '/v1/settings/prepare-memory', {})
    assert old['vectors']['embedded'] == 2 and old['passages']['embedded'] > 0
    old_index = effective_settings(settings).index
    old_snapshot = snapshot(old_index)

    def select(alias, payload):
        assert client.patch('/v1/settings', json={'assignments': {'embedding': alias}}).is_success
        return post(client, '/v1/settings/prepare-memory', payload)

    normal = select('same-a', {})
    assert 'vector_reuse' not in normal
    assert normal['vectors']['embedded'] == 2 and normal['passages']['embedded'] > 0

    reuse = {'reuse_existing_vectors': True}
    copied = select('same-b', reuse)
    assert copied['vector_reuse'] == {'source_found': True, 'whole': 2, 'passages': old['passages']['embedded']}
    assert copied['vectors']['embedded'] == copied['passages']['embedded'] == 0
    current = effective_settings(settings).index
    assert current != old_index
    assert {event, scene} <= {ref.split(':', 1)[1] for ref in lookup(client, 'semantic')['selected_refs']}

    unrelated = select('different', reuse)
    assert unrelated['vector_reuse'] == {'source_found': False, 'whole': 0, 'passages': 0}
    assert unrelated['vectors']['embedded'] == 2

    dimension = 3
    changed_dimension = select('different-size', reuse)
    assert changed_dimension['dimension'] == 3 and not changed_dimension['vector_reuse']['source_found']
    assert changed_dimension['vectors']['embedded'] == 2

    assert snapshot(old_index) == old_snapshot
    dimension = 2
    assert client.patch('/v1/settings', json={'assignments': {'embedding': 'original'}}).is_success
    assert effective_settings(settings).index == old_index
    assert {event, scene} <= {ref.split(':', 1)[1] for ref in lookup(client, 'semantic')['selected_refs']}
