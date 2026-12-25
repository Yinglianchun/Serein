import json
import sqlite3
from contextlib import closing
from datetime import datetime

from serein.compat.germany.raw_events import RawEventStore
from serein.compat.raw_archive import seed_raw_archive
from serein.core.store import Store
from serein.extensions import pipeline
from test_live_clients import live


def test_ingest_retries_preserve_raw_and_never_create_memories(live):
    settings, client = live
    payload = {'source': 'assistant_bridge_codex', 'events': [
        {'source_event_id': 'assistant-message:7', 'role': 'user', 'text': '窗边风铃响了',
         'conversation_id': 'assistant-session:1', 'session_id': 'chosen-thread', 'metadata': {'assistant_message_id': 7}},
        {'source_event_id': 'tool:8', 'role': 'tool', 'text': 'must not become dialogue'},
    ]}
    first = client.post('/api/ingest-raw', json=payload).json()
    assert (first['inserted'], first['rejected']) == (1, 1)
    retry = client.post('/api/ingest-raw', json=payload).json()
    assert retry['duplicate'] == 1
    assert retry['items'][0]['id'] == first['items'][0]['id']
    found = client.get('/api/search-raw', params={'q': '风铃', 'session_id': 'chosen-thread'}).json()
    assert found['items'][0]['metadata']['assistant_message_id'] == 7
    assert client.get('/api/search-raw', params={'q': '风铃', 'session_id': 'other-thread'}).json()['count'] == 0
    assert client.post('/api/search-raw', json={'q': '风铃'}).json()['count'] == 1
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute('select count(*) from documents').fetchone()[0] == 0
    client.headers.pop('Authorization')
    assert client.post('/api/ingest-raw', json=payload).status_code == 401


def test_host_turn_is_eligible_once_and_message_ids_are_unique_across_sessions(live):
    settings, client = live
    pipeline.initialize(settings.database)
    clock = datetime.fromisoformat('2026-06-02T03:01:00+08:00')
    user = {'source_event_id': 'chat-1:42:user', 'role': 'user', 'text': '周六见？',
            'created_at': '2026-06-01T10:00:00+08:00'}
    reply = {'source_event_id': 'chat-1:42:assistant', 'role': 'assistant', 'text': '周六见。',
             'created_at': '2026-06-01T10:00:05+08:00'}
    turn = {'source': 'bookclub-host', 'session_id': 'chat-1', 'conversation_id': 'thread-1',
            'events': [user, reply]}
    path = '/api/ingest-raw'
    first = client.post(path, json={**turn, 'events': [user]}).raise_for_status().json()
    assert first['inserted'] == 1
    assert pipeline.new_batch(settings.database, include_recent=False, clock=clock) is None

    complete = client.post(path, json=turn).raise_for_status().json()
    assert (complete['inserted'], complete['duplicate'], complete['rejected']) == (1, 1, 0)
    other = {**turn, 'session_id': 'chat-2', 'conversation_id': 'thread-2'}
    retry = client.post(path, json=other).raise_for_status().json()
    assert retry['duplicate'] == 2
    ids = [item['id'] for item in complete['items']]
    assert [item['id'] for item in retry['items']] == ids

    batch = pipeline.new_batch(settings.database, include_recent=False, clock=clock)
    messages = json.loads(batch['input_json'])['messages']
    assert [(m['id'], m['source'], m['original_session_id'], m['role']) for m in messages] == [
        (ids[0], 'bookclub-host', 'chat-1', 'user'), (ids[1], 'bookclub-host', 'chat-1', 'assistant')]


def test_transplant_preserves_ids_source_rows_and_search(tmp_path):
    source = tmp_path/'raw.sqlite'; target = tmp_path/'serein.db'
    archive = RawEventStore({'raw_events': {'db_path': str(source)}})
    record = {'role': 'assistant', 'source_event_id': 'original-42', 'text': '保留旧日的风铃',
              'created_at': '2026-09-01T12:00:00Z', 'metadata': {'marker': 'unchanged'}}
    archive.ingest([record], source='original')
    archive.ingest([record], source='original')
    with Store(target):pass
    assert seed_raw_archive(target, source)['original_rows_exact']
    migrated = RawEventStore({'raw_events': {'db_path': str(target)}})
    assert migrated.search('风铃')['items'] == archive.search('风铃')['items']
    assert migrated.ingest([record], source='original')['duplicate'] == 1
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 9
