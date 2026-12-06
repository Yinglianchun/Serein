"""Resume snapshot read work, without weakening malformed-record contracts."""
import json
import sqlite3

import pytest
from test_public_features import settings
from fastapi.testclient import TestClient
from serein.api.http import create_app
from serein.core.reader import Reader
from serein.core.store import Store, digest, encode, promoted_scene_id
from serein.core.personal import Personal
from serein.deployment import save_settings



def client_for(settings):
    save_settings(settings.database, {'features': {'resume': True}, 'resume': {
        'latest_shadow': False, 'favorite_scenes': False, 'recent_events': False,
        'recent_scenes': False, 'recent_originals': False, 'pending_originals': False,
        'selected_memories': False}})
    return TestClient(create_app(settings, token='synthetic', live=True),
        headers={'Authorization': 'Bearer synthetic'}, raise_server_exceptions=False)


def read_all(client, arguments):
    response = client.post('/v1/extensions/resume', json=arguments)
    if response.status_code != 200: return response, []
    page = response.json(); items = list(page['items']); seen = set()
    while page['has_more']:
        assert page['next_cursor'] not in seen
        seen.add(page['next_cursor'])
        following = client.post('/v1/extensions/resume', json={**arguments, 'cursor': page['next_cursor']})
        assert following.status_code == 200, following.text
        page = following.json()
        assert page['collection_id'] == response.json()['collection_id']
        items.extend(page['items'])
    return response, items


@pytest.mark.parametrize('kind', ['scene', 'event'])
def test_store_surface_preserves_original_identifier_contract(settings, kind):
    with Store(settings.database) as store:
        store.create(37, kind, 'Numeric caller ID', 'body')
        if kind == 'event':
            # Existing promoted_scene_id expects a string; do not hide that error.
            with pytest.raises(TypeError): store.surface_state(37)
        else:
            assert store.surface_state(37)['document_id'] == 37
            assert store.surface_state('37')['document_id'] == '37'
    with Reader(settings.database) as reader:
        reader.store.conn.execute('BEGIN')
        assert reader.read(37, with_evidence=False)['surface_state']['document_id'] == '37'


@pytest.mark.parametrize('snapshot', [False, True])
@pytest.mark.parametrize('kind', ['scene', 'event'])
@pytest.mark.parametrize('revision', [None, 1, 2])
def test_current_decoded_once_only_in_read_snapshot(settings, monkeypatch, snapshot, kind, revision):
    key = kind+'_snapshot'
    with Store(settings.database) as store:
        store.create(key, kind, 'Current', 'current', revision=2, metadata={'probe': 'current'})
        store._add_revision(key, 1, 'Old', 'old', {'probe': 'historical'}, 'old')
    Personal(settings.database).save('annotation', 'note', {'content': 'annotation', 'role': 'user'}, document_id=key)
    statements = []; decodes = []
    loads = json.loads
    def decode(value, *args, **kwargs):
        if isinstance(value, str):
            decodes.append(value)
        return loads(value, *args, **kwargs)
    monkeypatch.setattr(json, 'loads', decode)
    with Reader(settings.database) as reader:
        reader.store.conn.set_trace_callback(statements.append)
        if snapshot:
            reader.store.conn.execute('BEGIN')
        result = reader.read(kind+':'+key, revision=revision, with_evidence=False)
        assert reader.store.conn.in_transaction == snapshot
    assert result['document']['body_md'] == ('old' if revision == 1 else 'current')
    assert result['annotations'][0]['content'] == 'annotation'
    assert decodes.count(encode({'probe': 'current'})) == (1 if snapshot else 2)+int(revision == 2)
    assert decodes.count(encode({'probe': 'historical'})) == int(revision == 1)
    queries = [q for q in statements if q.startswith('SELECT d.*, r.number') and f"WHERE d.id='{key}'" in q]
    assert len(queries) == (1 if snapshot else 2)+int(revision is not None)


@pytest.mark.parametrize('snapshot', [False, True])
def test_autocommit_can_observe_later_state_but_snapshot_cannot(settings, monkeypatch, snapshot):
    with Store(settings.database) as store:
        store.conn.execute('PRAGMA journal_mode=WAL')
        store.create('scene_race', 'scene', 'S', 'body')
    original = Store.read; changed = False
    def read(store, key, **kwargs):
        nonlocal changed
        result = original(store, key, **kwargs)
        if store is reader.store and not changed:
            changed = True
            with Store(settings.database) as writer:
                writer.conn.execute("UPDATE documents SET manual_surface=0 WHERE id='scene_race'")
        return result
    with Reader(settings.database) as reader:
        monkeypatch.setattr(Store, 'read', read)
        if snapshot: reader.store.conn.execute('BEGIN')
        result = reader.read('scene_race', with_evidence=False)
        assert result['surface_state']['reasons'] == ([] if snapshot else ['manual_disabled'])
        assert reader.store.conn.in_transaction == snapshot
    assert changed


@pytest.mark.parametrize('case', ['partial', 'full', 'promoted', 'replaced', 'manual', 'archived'])
def test_history_uses_current_surface_and_exact_source_coverage(settings, case):
    with Store(settings.database) as store:
        store.create('event_old', 'event', 'Current', 'new body', revision=2)
        store._add_revision('event_old', 1, 'Old', 'old body', {}, 'old')
        store.create('scene_cover', 'scene', 'Cover', 'body')
        a = store.add_source('a', 'source a'); b = store.add_source('b', 'source b')
        store.bind('event_old', a); store.bind('event_old', b)
        store.bind('scene_cover', a)
        if case == 'full': store.bind('scene_cover', b)
        if case == 'promoted':
            store.create(promoted_scene_id('event_old'), 'scene', 'Promotion', 'body', metadata={'promoted_from_event': {'id': 'event_old'}})
        if case == 'replaced': store.conn.execute("INSERT INTO event_replacements VALUES ('event_old','event_new','synthetic','{}')")
        if case == 'manual': store.set_manual_surface('event_old', None)
        if case == 'archived': store.set_lifecycle('event_old', 'archived')
        expected = store.surface_state('event_old')
    with Reader(settings.database) as reader:
        reader.store.conn.execute('BEGIN')
        old = reader.read('event:event_old', revision=1)
        assert old['surface_state'] == expected
        assert old['document']['body_md'] == 'old body'
        assert old['evidence'] == [] and old['evidence_scope'] == 'unavailable_for_revision'
    reason = {'full': 'covered_by_scene', 'promoted': 'promoted_to_scene', 'replaced': 'replaced_by_event', 'manual': 'manual_unreviewed', 'archived': 'archived'}.get(case)
    assert expected['reasons'] == ([reason] if reason else [])


@pytest.mark.parametrize('table', ['revisions', 'personal_records', 'event_replacements', 'evidence_bindings'])
def test_snapshot_reuse_does_not_bypass_read_permissions(settings, table):
    with Store(settings.database) as store: store.create('event_permission', 'event', 'E', 'body')
    with Reader(settings.database) as reader:
        reader.store.conn.execute('BEGIN')
        reader.store.conn.set_authorizer(lambda action, name, *args: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and name == table else sqlite3.SQLITE_OK)
        with pytest.raises(sqlite3.DatabaseError): reader.read('event_permission', with_evidence=False)


@pytest.mark.parametrize('damage', ['favorite', 'revision', 'annotation'])
@pytest.mark.parametrize('favorites', [False, True])
@pytest.mark.parametrize('selected', [False, True])
def test_disabled_favorite_still_rejects_unselected_bad_record(settings, damage, favorites, selected):
    client = client_for(settings)
    with Store(settings.database) as store:
        store.create('scene_good', 'scene', 'Good', 'body')
        store.create('scene_bad', 'scene', 'Bad', 'body')
    Personal(settings.database).save('favorite', 'scene_bad', {'favorite': True}, document_id='scene_bad')
    save_settings(settings.database, {'resume': {'pending_originals': False, 'selected_memories': True, 'selected_ids': ['scene_bad' if selected else 'scene_good']}})
    with Store(settings.database) as store:
        if damage == 'favorite': store.conn.execute("UPDATE personal_records SET payload_json='{invalid' WHERE scope='favorite' AND document_id='scene_bad'")
        elif damage == 'revision': store.conn.execute("UPDATE revisions SET metadata_json='{invalid' WHERE document_id='scene_bad'")
        else: store.conn.execute("INSERT INTO personal_records VALUES ('annotation','bad','scene_bad','{invalid',1,0,'old','old')")
    response = client.post('/v1/extensions/resume', json={'selection': {'favorite_scenes': favorites}})
    if damage == 'favorite':
        # SQLite json_extract errors retain the existing storage-error contract.
        assert response.status_code == 503 and response.json()['reason'] == 'storage_unavailable'
        assert response.json()['detail'] == 'Memory storage unavailable'
    else:
        assert response.status_code == 400 and 'Expecting property name' in response.json()['detail']
    client.close()


@pytest.mark.parametrize('kind', ['scene', 'event'])
@pytest.mark.parametrize('lifecycle', ['active', 'archived'])
def test_favorite_kind_and_lifecycle_preserve_selection_and_complete_pages(settings, kind, lifecycle):
    client = client_for(settings)
    key = kind+'_favorite'
    with Store(settings.database) as store:
        store.create(key, kind, 'Synthetic favorite', 'x'*18000, lifecycle=lifecycle)
    Personal(settings.database).save('favorite', key, {'favorite': True}, document_id=key)
    Personal(settings.database).save('annotation', 'note', {'content': 'note', 'role': 'user'}, document_id=key)
    for enabled in (False, True):
        args = {'selection': {'pending_originals': False, 'favorite_scenes': enabled,
            'selected_memories': True, 'selected_ids': [key], 'recent_events': True, 'recent_scenes': True}}
        response, items = read_all(client, args)
        assert response.status_code == 200
        assert response.json()['total_favorites'] == int(enabled and kind == 'scene' and lifecycle == 'active')
        assert response.json()['total_selected_memories'] == int(lifecycle == 'active')
        assert response.json()['total_items'] == int(lifecycle == 'active')
        if lifecycle == 'active':
            assert sum(i['body_complete'] for i in items) == 1
            assert ''.join(i['body_md'] for i in items) == 'x'*18000
            assert {i['section'] for i in items} == ({'favorite'} if enabled and kind == 'scene' else {'selected_memory'})
        else: assert items == []
    client.close()


def test_full_cursor_chain_typed_missing_ids_and_selector_precedence(settings):
    client = client_for(settings)
    with Store(settings.database) as store:
        for key, kind in [('scene_a','scene'), ('scene_b','scene'), ('event_a','event')]:
            store.create(key, kind, key, key+'x'*18000, created_at='2026-01-01T00:00:00Z')
    Personal(settings.database).save('favorite', 'scene_a', {'favorite': True}, document_id='scene_a')
    args = {'selection': {'pending_originals': False, 'favorite_scenes': False, 'selected_memories': True,
        'selected_ids': ['scene_a', 'event:event_a', 'scene:missing'], 'recent_events': True, 'recent_scenes': True}}
    response, items = read_all(client, args)
    assert response.status_code == 200
    starts = [i for i in items if i['body_offset'] == 0]
    # Typed IDs remain caller-selected identities; existing projection/dedup is preserved.
    assert [(i['id'], i['section']) for i in starts] == [('scene_a','selected_memory'), ('event:event_a','selected_memory'), ('event_a','recent_event'), ('scene_b','recent_scene')]
    assert response.json()['total_selected_memories'] == 2 and response.json()['total_favorites'] == 0
    assert sum(i['body_complete'] for i in items) == 4
    enabled, enabled_items = read_all(client, {**args, 'selection': {**args['selection'], 'favorite_scenes': True}})
    assert enabled.status_code == 200 and enabled_items[0]['section'] == 'favorite'
    assert enabled.json()['total_favorites'] == 1 and enabled.json()['total_items'] == 4
    assert client.post('/v1/extensions/resume', json={**args, 'cursor':'bad'}).status_code == 400
    stale = client.post('/v1/extensions/resume', json={**args, 'cursor':'0'*64+':0:0'})
    assert stale.status_code == 400 and 'Continuity material changed' in stale.json()['detail']
    assert client.post('/v1/extensions/resume', json=args, headers={'Authorization':'Bearer wrong'}).status_code == 401
    assert client.post('/v1/extensions/resume', json={'selection': {'selected_ids': [{}]}}).status_code == 422
    save_settings(settings.database, {'features': {'resume': False}})
    assert client.post('/v1/extensions/resume', json=args).status_code == 404
    client.close()


def test_old_reader_schema_without_personal_annotations(tmp_path):
    path = tmp_path/'v5.db'
    from pathlib import Path
    import serein.core.store as module
    with sqlite3.connect(path, isolation_level=None) as conn:
        for name in ['schema.sql', 'schema_v2.sql', 'schema_v3.sql', 'schema_v4.sql', 'schema_v5.sql']:
            conn.executescript(Path(module.__file__).with_name(name).read_text(encoding='utf-8'))
        conn.execute("INSERT INTO documents VALUES ('scene_legacy','scene',1,'active',1,'old','old')")
        conn.execute("INSERT INTO revisions VALUES ('scene_legacy',1,'Legacy','old body',?,'{}','old')", (digest('old body'),))
    with Reader(path) as reader:
        reader.store.conn.execute('BEGIN')
        result = reader.read('scene:scene_legacy', with_evidence=False)
        assert result['readable'] and result['document']['body_md'] == 'old body'
        assert 'annotations' not in result
        assert reader.store.conn.execute('PRAGMA user_version').fetchone()[0] == 5


@pytest.mark.parametrize('enabled,count', [(False, 1), (True, 502)])
@pytest.mark.parametrize('damage', ['none', 'json', 'utf8'])
def test_raw_error_priority_matches_main_even_when_deselected_or_over_cap(settings, enabled, count, damage):
    client = client_for(settings)
    # TEXT with damaged UTF-8 is a data-compatibility fixture, not a real DB.
    # SQLite may consider its JSON valid; Python's default TEXT decoder cannot
    # read it. The old main query evaluates/fetches before deselection or limits.
    bad = bytes.fromhex('7b226e6f7465223a22ff227d') if damage == 'utf8' else '{invalid' if damage == 'json' else '{}'
    with Store(settings.database) as store, store.transaction(immediate=True):
        store.conn.executemany('INSERT INTO raw_events '
            '(source,source_event_id,event_hash,role,text,created_at,ingested_at,session_id,metadata_json) '
            'VALUES (?,?,?,?,?,?,?,?,CAST(? AS TEXT))', [('synthetic', str(i), 'synthetic-'+str(i), 'user', 'synthetic raw',
            '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '', bad if i == count-1 else '{}') for i in range(count)])
        valid = store.conn.execute('SELECT json_valid(metadata_json) FROM raw_events ORDER BY id DESC LIMIT 1').fetchone()[0]
    # Honor the existing main READABLE guard on SQLite builds that reject these
    # bytes as JSON; no test is skipped and no decoder is relaxed.
    expected = 503 if damage == 'utf8' and valid else 413 if enabled else 200
    response = client.post('/v1/extensions/resume', json={'selection': {'pending_originals': enabled}})
    assert response.status_code == expected, response.text
    if expected == 503:
        assert response.json()['reason'] == 'storage_unavailable'
        assert response.json()['detail'] == 'Memory storage unavailable'
    elif expected == 413:
        assert response.json()['detail'] == 'Selected continuity materials exceed the limit; reduce selections. Nothing was truncated.'
    else:
        assert response.json()['total_items'] == response.json()['total_pending_originals'] == 0
    client.close()
