"""Synthetic old-window recovery; no production data or real model calls."""
import asyncio
from copy import deepcopy
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from test_public_features import settings, ingest, synthetic_runner, output_for
from serein.core.store import Store, encode, Conflict
from serein.extensions import pipeline as p, pipeline_recovery as recovery
from serein.api.http import create_app
from serein import work_tasks


def freeze(settings):
    p.initialize(settings.database)
    batch = p.new_batch(settings.database, True)
    return batch, json.loads(batch['input_json'])


def history(settings, data, *, key='route:synthetic', legacy=False, runner=synthetic_runner):
    origin = {k: deepcopy(data[k]) for k in ('contract', 'runtime_revision', 'routing_messages', 'tracks',
             'next_track_ordinal', 'scope', 'recent', 'day', 'input_policy') if k in data}
    batch = {'id': key, 'scope': data['scope'], 'input_json': encode(origin)}
    with Store(settings.database) as store:
        store.conn.execute("INSERT INTO pipeline_batches(id,scope,input_json,status) VALUES (?,?,?,'routing_only')",
                           (key, data['scope'], encode(origin)))
    routed = asyncio.run(p.route_batch(settings.database, batch, origin, runner))
    with Store(settings.database) as store, store.transaction(immediate=True):
        p.track_state.persist(store.conn, routed['track_state_updates'], data['scope'])
        if legacy:
            for a in routed['assignments']:
                store.conn.execute('INSERT OR REPLACE INTO pipeline_routes VALUES (?,?)',
                                   (a['source_message_id'], encode(a)))
        else:
            origin['routing_result'] = routed
            recovery.record_routes(store.conn, key, routed['assignments'])
        store.conn.execute("UPDATE pipeline_batches SET status='routed',input_json=? WHERE id=?", (encode(origin), key))
    return routed


def move_card(settings, routed, *, missing=False):
    card = deepcopy(routed['tracks'][0])
    card.update(last_session_id='later-window', recent_source_message_ids=[999],
                throughline='LATER WINDOW MUST NOT ENTER OLDER PLAN')
    with Store(settings.database) as store:
        if missing:
            store.conn.execute('DELETE FROM pipeline_tracks WHERE id=?', (card['track_id'],))
        else:
            store.conn.execute('UPDATE pipeline_tracks SET scope=?,card_json=? WHERE id=?',
                               ('later-window', encode(card), card['track_id']))
    return card


def test_router_replays_two_frames_when_previous_reply_clock_is_later(settings):
    from serein.compat.raw_archive import raw_archive
    raw_archive(settings).ingest([
        {'source_event_id':str(i),'session_id':'books','role':role,'text':'Book club '+str(i),
         'created_at':'2025-01-01T00:'+stamp+'Z','metadata':{'timestamp_source':clock}}
        for i,(role,stamp,clock) in enumerate([
            ('user','00:00','proxy_received'),('assistant','01:00','response_completed'),
            ('user','00:49','proxy_received'),('assistant','01:30','response_completed')])
    ],source='test')
    _, data = freeze(settings)
    data['input_policy']['max_input_chars'] = 30
    with Store(settings.database, read_only=True) as store:
        data['routing_messages'] = [p.task_message(row) for row in store.conn.execute('SELECT * FROM raw_events ORDER BY id')]
    routed = history(settings, data)
    with Store(settings.database, read_only=True) as store:
        producer = dict(store.conn.execute("SELECT * FROM pipeline_batches WHERE id='route:synthetic'").fetchone())
    frames = recovery._frames(settings.database, producer)
    assert [[m['id'] for m in frame['messages']] for frame in frames] == [[1, 2], [3, 4]]
    assert frames[-1]['tracks'] == routed['tracks']
    assert p.cached_route_result(settings.database, data)['assignments'] == routed['assignments']
    from test_pipeline_snapshot_compaction import legacy_compact
    compacted = {**producer, 'status':'done', 'input_json':encode(legacy_compact(json.loads(producer['input_json'])))}
    assert recovery._frames(settings.database, compacted) == frames
    async def no_model(*args):
        pytest.fail('accepted Router frame was rerun')
    assert asyncio.run(p.route_batch(settings.database, producer, data, no_model)) == routed


@pytest.mark.parametrize('backfilled', [False, True], ids=['later-timestamp', 'later-id'])
def test_foreign_track_frame_crossing_batch_start_does_not_block_routing(settings, backfilled):
    from serein.compat.raw_archive import raw_archive
    archive = raw_archive(settings)

    def add_pair(session, minute):
        archive.ingest([{'source_event_id': f'{session}-{minute}-{role}', 'session_id': session,
                         'role': role, 'text': f'Synthetic {session} {minute} {role}',
                         'created_at': f'2025-01-01T00:{minute:02}:{i:02}Z'}
                        for i, role in enumerate(('user', 'assistant'))], source='test')

    add_pair('first', 0)
    if backfilled:
        add_pair('current', 4)
        add_pair('first', 2)
    else:
        add_pair('first', 6)
        add_pair('current', 4)

    requests = []
    async def runner(role, request):
        if role == 'track_router':
            requests.append(request)
        return output_for(role, request)

    first = asyncio.run(p.advance(settings.database, include_recent=True, runner=runner))
    assert first['processed_originals'] == 4 and len(requests) == 1
    current = asyncio.run(p.advance(settings.database, include_recent=True, runner=runner))
    assert current['status'] == 'processed', current
    assert current['processed_originals'] == 2 and len(requests) == 2
    assert requests[1]['active_tracks'] == []
    assert [m['id'] for m in requests[1]['messages']] == ([3, 4] if backfilled else [5, 6])

    add_pair('current', 8)
    with Store(settings.database, read_only=True) as store:
        cards, _ = p.track_state.load_tracks(store, 'test', 'current', 7, p.task_message)
    assert {card['origin_session_id'] for card in cards} == {
        p.track_state.scope_for('test', session) for session in ('first', 'current')}


def test_earlier_id_in_another_window_still_obeys_the_source_clock(settings):
    ingest(settings)
    ingest(settings, 2)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET session_id='elsewhere',created_at='2025-02-01T00:00:00Z' WHERE id=2")
        for key in (2, 3, 4):
            with pytest.raises(p.RoutingRecoveryError, match='future source material'):
                p.track_state.assert_before(store,[{'track_id':'synthetic','recent_source_message_ids':[key]}],3,routed_ids={2})


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('missing', [False, True])
def test_recover_producer_without_rerouting_or_overwriting_later_card(settings, legacy, missing):
    ingest(settings)
    batch, data = freeze(settings)
    original = history(settings, data, legacy=legacy)
    later = move_card(settings, original, missing=missing)
    calls = []
    async def runner(role, request):
        calls.append(role)
        assert role != 'track_router'
        assert 'LATER WINDOW' not in request['prompt']
        return output_for(role, request)
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=runner))
    assert result['events'] == 1 and calls == ['event_curator', 'event_writer']
    with Store(settings.database, read_only=True) as store:
        frozen = json.loads(store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?', (batch['id'],)).fetchone()[0])
        assert frozen['routing_result']['recovered_route_sources'][0]['batch_id'] == 'route:synthetic'
        assert frozen['routing_result']['assignments'] == original['assignments']
        card = json.loads(store.conn.execute('SELECT card_json FROM pipeline_tracks').fetchone()[0])
        assert card == (original['tracks'][0] if missing else later)
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0] == 2
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=runner))['status'] == 'current'


def test_historical_recovery_never_overwrites_existing_card_without_anchor_metadata(settings):
    ingest(settings)
    batch, data = freeze(settings)
    routed = history(settings, data)
    later = deepcopy(routed['tracks'][0])
    later.pop('recent_source_message_ids', None)
    later.pop('recent_turns', None)
    later.update(last_session_id='later-window', throughline='LEGACY LATER CARD WITHOUT ANCHORS')
    with Store(settings.database) as store:
        store.conn.execute('UPDATE pipeline_tracks SET scope=?,card_json=? WHERE id=?',
                           ('later-window', encode(later), later['track_id']))
    async def runner(role, request):
        assert role != 'track_router'
        assert 'LEGACY LATER CARD WITHOUT ANCHORS' not in request['prompt']
        return output_for(role, request)
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=runner))
    assert result['events'] == 1
    with Store(settings.database, read_only=True) as store:
        frozen = json.loads(store.conn.execute(
            'SELECT input_json FROM pipeline_batches WHERE id=?', (batch['id'],)).fetchone()[0])
        assert frozen['routing_result']['recovered_route_sources'][0]['batch_id'] == 'route:synthetic'
        assert json.loads(store.conn.execute(
            'SELECT card_json FROM pipeline_tracks WHERE id=?', (later['track_id'],)).fetchone()[0]) == later


def test_completed_downstream_jobs_reuse_frozen_plan_after_historical_recovery(settings, monkeypatch):
    ingest(settings)
    batch, data = freeze(settings)
    routed = history(settings, data, legacy=True)
    settle = p.settle
    monkeypatch.setattr(p, 'settle', lambda *a: (_ for _ in ()).throw(RuntimeError('interrupted')))
    with pytest.raises(RuntimeError, match='interrupted'):
        asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))
    monkeypatch.setattr(p, 'settle', settle)
    with Store(settings.database) as store:
        frozen = json.loads(store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?', (batch['id'],)).fetchone()[0])
        frozen.pop('routing_result')  # old version saved component/jobs only
        store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?', (encode(frozen), batch['id']))
        outputs = dict(store.conn.execute('SELECT id,output_json FROM pipeline_jobs WHERE batch_id=?', (batch['id'],)))
    later = move_card(settings, routed)
    async def forbidden(*a):
        pytest.fail('accepted work was repeated')
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=forbidden))['events'] == 1
    with Store(settings.database, read_only=True) as store:
        assert dict(store.conn.execute('SELECT id,output_json FROM pipeline_jobs WHERE batch_id=?', (batch['id'],))) == outputs
        assert json.loads(store.conn.execute('SELECT card_json FROM pipeline_tracks').fetchone()[0]) == later


def test_legacy_cache_without_current_runtime_proof_requires_repair(settings):
    ingest(settings)
    _, data = freeze(settings)
    with Store(settings.database) as store:
        for message in data['routing_messages']:
            store.conn.execute('INSERT INTO pipeline_routes VALUES (?,?)',(message['id'],encode({
                'source_message_id':message['id'],
                'primary_track_id':'legacy-track',
                'context_track_ids':[],
                'routing_role':'primary_activity'})))
    with pytest.raises(p.RoutingRecoveryError, match='legacy-track'):
        p.cached_route_result(settings.database,data)


def test_source_snapshot_without_jobs_is_self_contained(settings):
    ingest(settings)
    _, data = freeze(settings)
    routed = history(settings, data)
    move_card(settings, routed)
    with Store(settings.database) as store:
        store.conn.execute("DELETE FROM pipeline_jobs WHERE batch_id='route:synthetic'")
    assert p.cached_route_result(settings.database, data)['assignments'] == routed['assignments']


def test_legacy_chunk_replay_never_uses_end_of_day_card_for_early_batch(settings):
    ingest(settings)
    _, early = freeze(settings)
    ingest(settings, 2)
    with Store(settings.database, read_only=True) as store:
        messages = [p.message(r) for r in store.conn.execute('SELECT * FROM raw_events ORDER BY id')]
    source = {**early, 'routing_messages': messages, 'input_policy': {'max_input_chars': 40}}
    async def router(role, request):
        output = output_for(role, request)
        output['track_updates'][0]['throughline'] = 'EARLY' if max(m['id'] for m in request['messages']) == 2 else 'FUTURE'
        return output
    routed = history(settings, source, legacy=True, runner=router)
    move_card(settings, routed)
    recovered = p.cached_route_result(settings.database, early)
    assert recovered['tracks'][0]['throughline'] == 'EARLY'
    assert recovered['recovered_route_sources'][0]['source_message_ids'] == [1, 2]


@pytest.mark.parametrize('damage', ['scope', 'message', 'bridge', 'ordinal', 'producer', 'incomplete'])
def test_incompatible_producer_never_bypasses_repair(settings, damage):
    ingest(settings)
    _, data = freeze(settings)
    routed = history(settings, data)
    move_card(settings, routed)
    with Store(settings.database) as store:
        row = store.conn.execute("SELECT * FROM pipeline_jobs WHERE batch_id='route:synthetic'").fetchone()
        request, output = json.loads(row['request_json']), json.loads(row['output_json'])
        if damage == 'scope':
            store.conn.execute("UPDATE pipeline_batches SET scope='foreign' WHERE id='route:synthetic'")
        elif damage == 'message':
            request['messages'][0]['content'] = 'CHANGED EVIDENCE'
        elif damage == 'bridge':
            output['message_assignments'][0]['routing_role'] = 'bridge'
        elif damage == 'ordinal':
            request['next_track_ordinal'] = 99
        elif damage == 'producer':
            request['batch_id'] = 'route:unrelated'
        else:
            output = None
        store.conn.execute('UPDATE pipeline_jobs SET request_json=?,output_json=? WHERE id=?',
                           (encode(request), encode(output) if output else None, row['id']))
    async def forbidden(*a):
        pytest.fail('unverifiable routes reached model')
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=forbidden))['status'] == 'needs_repair'
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0] == 0


def test_ambiguous_legacy_history_is_not_guessed(settings):
    ingest(settings)
    _, data = freeze(settings)
    history(settings, data, legacy=True)
    async def other(role, request):
        output = output_for(role, request)
        output['track_updates'][0]['throughline'] = 'different interpretation'
        return output
    routed = history(settings, data, key='route:other', legacy=True, runner=other)
    move_card(settings, routed)
    with pytest.raises(p.RoutingRecoveryError, match='ambiguous'):
        p.cached_route_result(settings.database, data)


def hold_bad_cache(settings):
    batch, data = freeze(settings)
    with Store(settings.database) as store:
        for m in data['routing_messages']:
            store.conn.execute('INSERT INTO pipeline_routes VALUES (?,?)', (m['id'], encode({
                'source_message_id': m['id'], 'primary_track_id': 'session_'+data['scope']+'_track_0005',
                'context_track_ids': [], 'routing_role': 'primary_activity'})))
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))
    assert result['status'] == 'needs_repair'
    return batch, data


def test_confirmed_rebuild_exits_hold_preserves_records_and_avoids_bad_cache(settings):
    ingest(settings)
    batch, data = hold_bad_cache(settings)
    with Store(settings.database) as store:
        store.conn.execute('INSERT INTO pipeline_jobs VALUES (?,?,?,?,?)',
                           (batch['id']+':event_writer:0:0', batch['id'], 'event_writer:0:0',
                            encode({'role': 'event_writer'}), encode({'event_draft': 'OLD DRAFT MUST SURVIVE'})))
    with pytest.raises(ValueError):
        asyncio.run(recovery.rebuild(settings.database, batch['id'], ''))
    result = asyncio.run(recovery.rebuild(settings.database, batch['id'], 'REBUILD_PIPELINE_BATCH'))
    assert result['status'] == 'rebuilt'
    with Store(settings.database, read_only=True) as store:
        old = store.conn.execute('SELECT * FROM pipeline_batches WHERE id=?', (batch['id'],)).fetchone()
        assert old['input_json'] == batch['input_json'] and old['status'] == 'superseded_repair'
        assert len(json.loads(old['result_json'])['discarded_route_cache']) == 2
        assert 'OLD DRAFT MUST SURVIVE' in store.conn.execute('SELECT output_json FROM pipeline_jobs').fetchone()[0]
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0] == 0
        assert store.conn.execute('SELECT count(*) FROM pipeline_routes').fetchone()[0] == 0
    with pytest.raises(ValueError, match='任务输入已更新'):
        p.submit(settings.database, batch['id']+':event_writer:0:0', {'event_draft': 'changed'})
    calls = []
    async def runner(role, request):
        calls.append(role)
        assert 'OLD DRAFT' not in request['prompt']
        return output_for(role, request)
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=runner))['events'] == 1
    assert calls == ['track_router', 'event_curator', 'event_writer']
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute('SELECT id FROM pipeline_tracks').fetchone()[0].endswith('_0006')
    with pytest.raises(Conflict):
        asyncio.run(recovery.rebuild(settings.database, batch['id'], 'REBUILD_PIPELINE_BATCH'))


@pytest.mark.parametrize('route_only', [False, True])
def test_confirmed_history_reset_survives_next_windows_in_both_scopes(settings, route_only):
    from serein.compat.raw_archive import raw_archive
    tracks=p.track_state
    archive=raw_archive(settings)
    def add(session, day, workspace):
        return archive.ingest([{'source_event_id':f'{session}-{day}-{role}',
            'session_id':session,'role':role,'text':f'Synthetic book plan {day} {role}',
            'created_at':f'2025-01-{day:02}T00:0{index}:00Z',
            'metadata':{'workspace_root':workspace}}
            for index,role in enumerate(('user','assistant'))],source='test')
    # Legacy cross-window cards have routes but no bounded accepted frames.
    add('b',1,'one');add('a',1,'two')
    p.initialize(settings.database)
    scopes={session:tracks.scope_for('test',session) for session in ('a','b')}
    with Store(settings.database) as store:
        for session,ids in [('b',[1,2]),('a',[3,4])]:
            key='session_'+scopes[session]+'_track_0042'
            tracks.persist(store.conn,[{'track_id':key,'subject':'Legacy book plan',
                'throughline':'FUTURE LEGACY TEXT MUST NOT ENTER ROUTER',
                'status':'active','event_policy':'rolling_engineering',
                'recent_source_message_ids':[999]}],scopes[session])
            for raw_id in ids:
                store.conn.execute('INSERT INTO pipeline_routes VALUES (?,?)',(raw_id,encode({
                    'source_message_id':raw_id,'primary_track_id':key,
                    'context_track_ids':[],'routing_role':'primary_activity'})))
                store.conn.execute("INSERT INTO raw_processing VALUES (?,'old','settled')",(raw_id,))
    add('a',2,'one');add('b',2,'two')
    for _ in range(2):
        result=asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
        assert result['status']=='needs_repair' and 'No bounded historical' in result['reason']
    with Store(settings.database,read_only=True) as store:
        held=[dict(row) for row in store.conn.execute("SELECT * FROM pipeline_batches WHERE status='needs_repair'")]
    if route_only:
        with Store(settings.database) as store:
            for batch in held:
                new_id='route:'+batch['id']
                store.conn.execute('UPDATE pipeline_batches SET id=? WHERE id=?',(new_id,batch['id']))
                batch['id']=new_id
    for batch in held:
        rebuilt=asyncio.run(recovery.rebuild(settings.database,batch['id'],'REBUILD_PIPELINE_BATCH'))
        async def cold(role,request):
            if role=='track_router':assert request['active_tracks']==[]
            assert 'FUTURE LEGACY TEXT' not in request['prompt']
            return output_for(role,request)
        result=asyncio.run(p.advance(settings.database,include_recent=True,runner=cold))
        assert result['status']=='routed' if route_only else result['events']==1
        with Store(settings.database,read_only=True) as store:
            data=json.loads(store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?',
                                               (rebuilt['batch_id'],)).fetchone()[0])
            if not route_only:assert data['task_snapshot_compacted']
            assert data['recovery_downgrade']['history_before_id'] in (5,7)
            assert data['routing_result']['tracks'][0]['track_id'].endswith('_0043')
    if route_only:
        # Settlement reuses the new daytime proof, without needing legacy cards.
        for _ in range(2):
            result=asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
            assert result['events']==1 and result['processed_originals']==2
    # The next window used to rediscover the unchanged missing historical card.
    add('a',3,'one');add('b',3,'two')
    for _ in range(2):
        result=asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
        assert result['events']==1 and result['processed_originals']==2
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==12
        assert store.conn.execute("SELECT count(*) FROM pipeline_tracks WHERE id LIKE '%_0042'").fetchone()[0]==2
    # A scope with no explicit reset still fails closed on the old history.
    add('unconfirmed',3,'one')
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
    assert result['status']=='needs_repair' and 'No bounded historical' in result['reason']


def test_rebuild_http_auth_confirm_target_and_busy_lease(settings):
    ingest(settings)
    batch, _ = hold_bad_cache(settings)
    app = create_app(settings, token='synthetic', live=True)
    client = TestClient(app)
    payload = {'batch_id': batch['id'], 'confirm': 'REBUILD_PIPELINE_BATCH'}
    assert client.post('/v1/pipeline/rebuild', json=payload).status_code == 401
    client.headers['Authorization'] = 'Bearer synthetic'
    assert client.post('/v1/pipeline/rebuild', json={**payload, 'confirm': ''}).status_code == 400
    # A real queued/running pipeline must retain exclusive ownership.
    work_tasks.enqueue(settings.database, 'pipeline')
    assert client.post('/v1/pipeline/rebuild', json=payload).json()['status'] == 'busy'
    work_tasks.pause(settings.database, 'pipeline')
    response = client.post('/v1/pipeline/rebuild', json=payload)
    assert response.status_code == 200 and response.json()['status'] == 'rebuilt'


@pytest.mark.parametrize('committed', [True, False])
def test_rebuild_refuses_processed_or_changed_originals_atomically(settings, committed):
    ingest(settings)
    batch, _ = hold_bad_cache(settings)
    with Store(settings.database) as store:
        if committed:
            store.conn.execute("INSERT INTO raw_processing VALUES (1,'another-operation','settled')")
        else:
            store.conn.execute("UPDATE raw_events SET text='changed' WHERE id=2")
    with pytest.raises(Conflict):
        asyncio.run(recovery.rebuild(settings.database, batch['id'], 'REBUILD_PIPELINE_BATCH'))
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute('SELECT status FROM pipeline_batches WHERE id=?', (batch['id'],)).fetchone()[0] == 'needs_repair'
        assert store.conn.execute('SELECT count(*) FROM pipeline_routes').fetchone()[0] == 2


def test_snapshot_and_provenance_publish_rollback_together(settings):
    ingest(settings)
    batch, data = freeze(settings)
    routed = asyncio.run(p.route_batch(settings.database, batch, data, synthetic_runner))
    with Store(settings.database) as store:
        with pytest.raises(RuntimeError), store.transaction(immediate=True):
            store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?', (encode({**data, 'routing_result': routed}), batch['id']))
            recovery.record_routes(store.conn, batch['id'], routed['assignments'])
            raise RuntimeError('interrupted publication')
        assert store.conn.execute('SELECT count(*) FROM pipeline_route_provenance').fetchone()[0] == 0
        assert store.conn.execute('SELECT count(*) FROM pipeline_routes').fetchone()[0] == 0
        assert 'routing_result' not in json.loads(store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?', (batch['id'],)).fetchone()[0])


def test_future_producer_job_is_not_shortened_into_a_fake_old_card(settings):
    ingest(settings)
    _, early = freeze(settings)
    ingest(settings, 2)
    with Store(settings.database, read_only=True) as store:
        messages = [p.message(r) for r in store.conn.execute('SELECT * FROM raw_events ORDER BY id')]
    # An existing producer frame inside one settlement window still cannot be trimmed.
    messages = [{**m, 'metadata': {**m['metadata'], 'timestamp_source': 'import_time'}} for m in messages]
    messages=[{**m,'created_at':'2025-01-01T00:02:00Z' if m['id']==3 else '2025-01-01T00:03:00Z'} if m['id']>2 else m for m in messages]
    source = {**early, 'routing_messages': messages, 'input_policy': {'max_input_chars': 5000}}
    routed = history(settings, source)
    move_card(settings, routed)
    with pytest.raises(p.RoutingRecoveryError, match='frozen input range'):
        p.cached_route_result(settings.database, early)


def test_future_anchor_in_jobless_snapshot_is_rejected(settings):
    ingest(settings)
    _, data = freeze(settings)
    routed = history(settings, data)
    move_card(settings, routed)
    with Store(settings.database) as store:
        store.conn.execute("DELETE FROM pipeline_jobs WHERE batch_id='route:synthetic'")
        source = json.loads(store.conn.execute("SELECT input_json FROM pipeline_batches WHERE id='route:synthetic'").fetchone()[0])
        source['routing_result']['tracks'][0]['recent_source_message_ids'] = [999]
        store.conn.execute("UPDATE pipeline_batches SET input_json=? WHERE id='route:synthetic'", (encode(source),))
    with pytest.raises(p.RoutingRecoveryError, match='future Track'):
        p.cached_route_result(settings.database, data)


def test_downstream_input_drift_cannot_attach_to_recovered_routes(settings, monkeypatch):
    ingest(settings)
    batch, data = freeze(settings)
    history(settings, data, legacy=True)
    monkeypatch.setattr(p, 'settle', lambda *a: (_ for _ in ()).throw(RuntimeError('interrupted')))
    with pytest.raises(RuntimeError):
        asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))
    with Store(settings.database) as store:
        row = store.conn.execute("SELECT * FROM pipeline_jobs WHERE batch_id=? AND role='event_curator:0'", (batch['id'],)).fetchone()
        request = json.loads(row['request_json'])
        request['component']['memberships'][0]['routing_role'] = 'bridge'
        store.conn.execute('UPDATE pipeline_jobs SET request_json=? WHERE id=?', (encode(request), row['id']))
    async def forbidden(*a):
        pytest.fail('drifted ownership reached a model')
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=forbidden))
    assert result['status'] == 'needs_repair' and 'downstream job' in result['reason']


def test_rebuild_preserves_published_events_other_caches_and_queue_priority(settings):
    ingest(settings)
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))['events'] == 1
    with Store(settings.database, read_only=True) as store:
        events = [tuple(r) for r in store.conn.execute('SELECT * FROM fact_events')]
        sources = [tuple(r) for r in store.conn.execute('SELECT * FROM fact_event_sources')]
        routes = [tuple(r) for r in store.conn.execute('SELECT * FROM pipeline_routes')]
    ingest(settings, 2)
    batch, data = hold_bad_cache(settings)
    with Store(settings.database) as store:
        store.conn.execute("INSERT INTO pipeline_batches(id,scope,input_json,status) VALUES ('later-held',?,?,'needs_repair')", (data['scope'], encode(data)))
    result = asyncio.run(recovery.rebuild(settings.database, batch['id'], 'REBUILD_PIPELINE_BATCH'))
    assert p.new_batch(settings.database, True)['id'] == result['batch_id']
    with Store(settings.database, read_only=True) as store:
        assert [tuple(r) for r in store.conn.execute('SELECT * FROM fact_events')] == events
        assert [tuple(r) for r in store.conn.execute('SELECT * FROM fact_event_sources')] == sources
        assert [tuple(r) for r in store.conn.execute('SELECT * FROM pipeline_routes')] == routes


def test_daily_flush_saves_producer_snapshot_and_route_provenance(settings, monkeypatch):
    from test_pipeline_limits import pairs
    from serein.compat.raw_archive import raw_archive
    from serein.deployment import save_settings
    raw_archive(settings).ingest([{'source_event_id': str(i), 'session_id': 'daytime',
        'role': m['role'], 'text': m['content'], 'created_at': m['created_at']}
        for i, m in enumerate(pairs(5, True))], source='test')
    save_settings(settings.database, {'models': [{'id': 'local', 'model': 'synthetic', 'base_url': 'http://127.0.0.1:9/v1'}],
                                     'assignments': {'track_router': 'local'}})
    original = p.route_batch
    async def routed(database, batch, data, runner):
        return await original(database, batch, data, synthetic_runner)
    monkeypatch.setattr(p, 'route_batch', routed)
    asyncio.run(p.flush_routes(settings.database))
    with Store(settings.database, read_only=True) as store:
        source = store.conn.execute("SELECT * FROM pipeline_batches WHERE status='routed'").fetchone()
        snapshot = json.loads(source['input_json'])['routing_result']
        p.validate_routing_result(json.loads(source['input_json']), snapshot)
        links = list(store.conn.execute('SELECT * FROM pipeline_route_provenance'))
        assert len(links) == 10 and all(row['batch_id'] == source['id'] for row in links)
        assert [json.loads(row['route_json']) for row in links] == snapshot['assignments']


def test_missing_cache_row_can_recover_from_persisted_provenance(settings):
    ingest(settings)
    _, data = freeze(settings)
    routed = history(settings, data)
    move_card(settings, routed)
    with Store(settings.database) as store:
        store.conn.execute('DELETE FROM pipeline_routes WHERE raw_id=1')
    assert p.cached_route_result(settings.database, data)['assignments'] == routed['assignments']


def test_missing_cache_never_reroutes_under_frozen_downstream_work(settings, monkeypatch):
    ingest(settings)
    batch, data = freeze(settings)
    history(settings, data, legacy=True)
    monkeypatch.setattr(p, 'settle', lambda *a: (_ for _ in ()).throw(RuntimeError('interrupted')))
    with pytest.raises(RuntimeError):
        asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))
    with Store(settings.database) as store:
        saved = json.loads(store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?', (batch['id'],)).fetchone()[0])
        saved.pop('routing_result')
        store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?', (encode(saved), batch['id']))
        store.conn.execute('DELETE FROM pipeline_routes')
    async def forbidden(*a):
        pytest.fail('cannot reroute while old ownership is still frozen')
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=forbidden))
    assert result['status'] == 'needs_repair' and 'route proof' in result['reason']


def test_rebuild_audits_orphan_provenance_before_invalidating_it(settings):
    ingest(settings)
    batch, data = hold_bad_cache(settings)
    with Store(settings.database) as store:
        row = store.conn.execute('SELECT route_json FROM pipeline_routes WHERE raw_id=1').fetchone()
        store.conn.execute('INSERT INTO pipeline_route_provenance VALUES (?,?,?)',
                           (1, 'route:missing', row[0]))
        store.conn.execute('DELETE FROM pipeline_routes WHERE raw_id=1')
    asyncio.run(recovery.rebuild(settings.database, batch['id'], 'REBUILD_PIPELINE_BATCH'))
    with Store(settings.database, read_only=True) as store:
        audit = json.loads(store.conn.execute('SELECT result_json FROM pipeline_batches WHERE id=?',
                                             (batch['id'],)).fetchone()[0])
        archived = next(item for item in audit['discarded_route_cache'] if item['raw_id'] == 1)
        assert archived['route_json'] is None
        assert archived['provenance']['batch_id'] == 'route:missing'
        assert store.conn.execute('SELECT count(*) FROM pipeline_route_provenance').fetchone()[0] == 0


@pytest.mark.parametrize('old_summary_first', [None, False])
def test_upgrade_rebuild_freezes_current_revision_and_preserves_old_producer(settings, old_summary_first):
    ingest(settings)
    batch, data = freeze(settings)
    history(settings, data)
    old_revision = 'synthetic-before-upgrade'
    with Store(settings.database) as store:
        for key in (batch['id'], 'route:synthetic'):
            row = store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?', (key,)).fetchone()
            old = json.loads(row[0]);old['runtime_revision'] = old_revision
            if old_summary_first is None:
                old['input_policy'].pop('curator_summary_first', None)
            else:
                old['input_policy']['curator_summary_first'] = old_summary_first
            store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?', (encode(old), key))
        producer = store.conn.execute("SELECT input_json FROM pipeline_batches WHERE id='route:synthetic'").fetchone()[0]
    held = asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))
    assert held['status'] == 'needs_repair' and held['repair_kind'] == 'runtime_contract'
    rebuilt = asyncio.run(recovery.rebuild(settings.database, batch['id'], 'REBUILD_PIPELINE_BATCH'))
    with Store(settings.database, read_only=True) as store:
        fresh = json.loads(store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?',
                                             (rebuilt['batch_id'],)).fetchone()[0])
        assert fresh['contract'] == p.CONTRACT
        assert fresh['runtime_revision'] == p.runtime_revision() != old_revision
        assert fresh['input_policy']['curator_summary_first'] is True
        assert store.conn.execute("SELECT input_json FROM pipeline_batches WHERE id='route:synthetic'").fetchone()[0] == producer


@pytest.mark.parametrize('status', ['routed', 'done', 'superseded_input_budget'])
def test_published_router_history_survives_runtime_upgrade(settings, status):
    from serein.extensions.pipeline_images import compact_batch_snapshot
    ingest(settings)
    _, data = freeze(settings)
    routed = history(settings, data)
    move_card(settings, routed)
    with Store(settings.database) as store:
        original = json.loads(store.conn.execute(
            "SELECT input_json FROM pipeline_batches WHERE id='route:synthetic'").fetchone()[0])
        original['runtime_revision'] = 'synthetic-before-upgrade'
        if status == 'done':original = compact_batch_snapshot(original)
        store.conn.execute("UPDATE pipeline_batches SET input_json=?,status=? WHERE id='route:synthetic'",
                           (encode(original), status))
        before = [tuple(r) for r in store.conn.execute('SELECT * FROM pipeline_jobs ORDER BY rowid')]
    recovered = p.cached_route_result(settings.database, data)
    assert recovered['assignments'] == routed['assignments']
    assert recovered['recovered_route_sources'][0]['batch_id'] == 'route:synthetic'
    with Store(settings.database, read_only=True) as store:
        assert [tuple(r) for r in store.conn.execute('SELECT * FROM pipeline_jobs ORDER BY rowid')] == before
        assert store.conn.execute("SELECT input_json FROM pipeline_batches WHERE id='route:synthetic'").fetchone()[0] == encode(original)
    async def continue_saved_routes(role, request):
        assert role != 'track_router'
        return output_for(role, request)
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=continue_saved_routes))
    assert result['status'] == 'processed' and result['events'] == 1
    assert result['processed_originals'] == 2 and result['pending'] == 0


def test_historical_track_loader_uses_accepted_early_frame_after_upgrade(settings):
    ingest(settings)
    _, early = freeze(settings)
    ingest(settings, 2)
    with Store(settings.database, read_only=True) as store:
        messages = [p.task_message(r) for r in store.conn.execute('SELECT * FROM raw_events ORDER BY id')]
    source = {**early, 'routing_messages': messages, 'input_policy': {'max_input_chars': 40}}
    async def router(role, request):
        output = output_for(role, request)
        output['track_updates'][0]['throughline'] = 'EARLY' if max(m['id'] for m in request['messages']) == 2 else 'FUTURE'
        return output
    routed = history(settings, source, runner=router)
    move_card(settings, routed)
    with Store(settings.database) as store:
        original = json.loads(store.conn.execute("SELECT input_json FROM pipeline_batches WHERE id='route:synthetic'").fetchone()[0])
        original['runtime_revision'] = 'synthetic-before-upgrade'
        store.conn.execute("UPDATE pipeline_batches SET input_json=? WHERE id='route:synthetic'", (encode(original),))
    with Store(settings.database, read_only=True) as store:
        cards, _ = p.track_state.load_tracks(store, 'test', 'books', 3, p.task_message)
    assert len(cards) == 1 and cards[0]['throughline'] == 'EARLY'
    assert cards[0]['recent_source_message_ids'] == [2]


@pytest.mark.parametrize('damage', ['contract', 'scope', 'unfinished', 'missing_seed', 'missing_proof', 'missing_jobs'])
def test_upgrade_does_not_accept_incomplete_or_incompatible_producer(settings, damage):
    ingest(settings)
    _, data = freeze(settings)
    history(settings, data)
    with Store(settings.database) as store:
        batch = dict(store.conn.execute("SELECT * FROM pipeline_batches WHERE id='route:synthetic'").fetchone())
        original = json.loads(batch['input_json'])
        original['runtime_revision'] = 'synthetic-before-upgrade'
        if damage == 'contract':original['contract'] = 'unsupported-contract'
        elif damage == 'scope':original['scope'] = 'another-scope'
        elif damage == 'unfinished':batch['status'] = 'routing_only'
        elif damage == 'missing_seed':original.pop('tracks')
        elif damage == 'missing_jobs':store.conn.execute('DELETE FROM pipeline_jobs WHERE batch_id=?', (batch['id'],))
        else:
            row = store.conn.execute('SELECT * FROM pipeline_jobs WHERE batch_id=?', (batch['id'],)).fetchone()
            request = json.loads(row['request_json']);request.pop('routing_frame')
            store.conn.execute('UPDATE pipeline_jobs SET request_json=? WHERE id=?', (encode(request), row['id']))
        batch['input_json'] = encode(original)
    with pytest.raises(p.RoutingRecoveryError, match='incompatible frozen contract') as error:
        recovery._frames(settings.database, batch)
    assert 'producer=route:synthetic' in str(error.value)
    assert "runtime_revision='synthetic-before-upgrade'" in str(error.value)
    assert 'current_runtime_revision=' in str(error.value)


def legacy_history_gap(settings):
    ingest(settings)
    p.initialize(settings.database)
    scope = p.track_state.scope_for('test', 'books')
    key = 'session_'+scope+'_track_0042'
    with Store(settings.database) as store:
        p.track_state.persist(store.conn, [{'track_id': key, 'subject': 'Legacy book plan',
            'throughline': 'UNPROVED LEGACY HISTORY', 'status': 'active',
            'event_policy': 'rolling_engineering', 'recent_source_message_ids': [999]}], scope)
        for raw_id in (1, 2):
            store.conn.execute('INSERT INTO pipeline_routes VALUES (?,?)', (raw_id, encode({
                'source_message_id': raw_id, 'primary_track_id': key,
                'context_track_ids': [], 'routing_role': 'primary_activity'})))
            store.conn.execute("INSERT INTO raw_processing VALUES (?,'old','settled')", (raw_id,))
    ingest(settings, 2)
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))
    assert result['status'] == 'needs_repair' and 'No bounded historical' in result['reason']
    return result['batch_id']


@pytest.mark.parametrize('skip_after_routing', [False, True])
def test_confirmed_history_reset_survives_retained_downstream_failure(settings, skip_after_routing):
    batch_id = legacy_history_gap(settings)
    rebuilt = asyncio.run(recovery.rebuild(settings.database, batch_id, 'REBUILD_PIPELINE_BATCH'))
    async def broken_curator(role, request):
        assert 'UNPROVED LEGACY HISTORY' not in request['prompt']
        if role == 'event_curator':
            raise OSError('Synthetic downstream failure after accepted routing')
        return output_for(role, request)
    for _ in range(2):
        with pytest.raises(OSError, match='Synthetic downstream'):
            asyncio.run(p.advance(settings.database, include_recent=True, runner=broken_curator))
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=broken_curator))['status'] == 'retained'
    with Store(settings.database, read_only=True) as store:
        row = store.conn.execute('SELECT * FROM pipeline_batches WHERE id=?', (rebuilt['batch_id'],)).fetchone()
        assert row['status'] == 'waiting_materials'
        assert json.loads(row['input_json'])['routing_result']['assignments']
        assert store.conn.execute('SELECT count(*) FROM pipeline_route_provenance WHERE batch_id=?',
                                  (rebuilt['batch_id'],)).fetchone()[0] == 2
    if skip_after_routing:
        asyncio.run(recovery.recover_batch(settings.database, rebuilt['batch_id'], 'skip', 'SKIP_PIPELINE_BATCH'))
    ingest(settings, 3)
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))
    assert result['status'] == 'processed' and result['events'] == 1


@pytest.mark.parametrize('malformed_snapshot', [False, True])
def test_skipping_unrouted_rebuild_does_not_publish_a_history_reset(settings, malformed_snapshot):
    batch_id = legacy_history_gap(settings)
    rebuilt = asyncio.run(recovery.rebuild(settings.database, batch_id, 'REBUILD_PIPELINE_BATCH'))
    asyncio.run(recovery.recover_batch(settings.database, rebuilt['batch_id'], 'skip', 'SKIP_PIPELINE_BATCH'))
    with Store(settings.database) as store:
        assert store.conn.execute('SELECT count(*) FROM pipeline_route_provenance').fetchone()[0] == 0
        if malformed_snapshot:
            row = store.conn.execute("SELECT id,input_json FROM pipeline_batches WHERE status='done'").fetchone()
            data = json.loads(row['input_json'])
            data['routing_result'] = {'_public_normalized': True}
            store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?', (encode(data), row['id']))
    ingest(settings, 3)
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))
    assert result['status'] == 'needs_repair' and 'No bounded historical' in result['reason']


@pytest.mark.parametrize('status', ['pending', 'paused_failure', 'retry_wait', 'needs_repair',
                                  'superseded_input_budget', 'superseded_repair'])
def test_history_reset_uses_accepted_routing_independently_of_later_status(settings, status):
    batch_id = legacy_history_gap(settings)
    rebuilt = asyncio.run(recovery.rebuild(settings.database, batch_id, 'REBUILD_PIPELINE_BATCH'))
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=synthetic_runner))['events'] == 1
    ingest(settings, 3)
    with Store(settings.database) as store:
        store.conn.execute('UPDATE pipeline_batches SET status=? WHERE id=?', (status, rebuilt['batch_id']))
        cards, _ = p.track_state.load_tracks(store, 'test', 'books', 5, p.task_message)
        assert len(cards) == 1 and cards[0]['track_id'].endswith('_0043')
        assert cards[0]['recent_source_message_ids'] == [4]


def daytime_backlog(settings, monkeypatch, *, count=188, processed=32):
    from test_route_scope_holds import api
    from serein.compat.raw_archive import raw_archive

    def respond(request):
        out = output_for(request['role'], request)
        if request['role'] == 'track_router':
            out['track_updates'][0]['throughline'] = 'Through message ' + str(request['messages'][-1]['id'])
        return out

    calls = api(settings, monkeypatch, respond)
    raw_archive(settings).ingest([
        {'source_event_id': str(i), 'session_id': 'day', 'role': 'user' if i % 2 else 'assistant',
         'text': f'Book club plan {i}', 'created_at': '2025-01-01T00:00:00Z'}
        for i in range(1, count + 1)], source='test')
    asyncio.run(p.flush_routes(settings.database))
    frames = [[m['id'] for m in r['messages']] for r in calls]
    assert [len(x) for x in frames] == [40] * (count // 40) + ([count % 40] if count % 40 else [])
    with Store(settings.database) as store:
        store.conn.execute("INSERT INTO raw_processing SELECT id,'earlier','settled' FROM raw_events WHERE id<=?",
                           (processed,))
    calls.clear()
    return calls


def continue_pipeline(settings):
    client = TestClient(create_app(settings, token='test', live=True), headers={'Authorization': 'Bearer test'})
    task = client.post('/v1/pipeline/next', json={'include_recent': True}).json()
    assert task['status'] == 'queued'
    return asyncio.run(work_tasks.execute(settings.database, 'pipeline',
        lambda: work_tasks.work(settings, 'pipeline', task['arguments']), queued_id=task['run_id']))


def test_continue_settles_offset_daytime_frames_without_future_cards(settings, monkeypatch):
    calls = daytime_backlog(settings, monkeypatch)
    with Store(settings.database, read_only=True) as store:
        receipts = list(store.conn.execute('SELECT * FROM pipeline_route_provenance ORDER BY raw_id'))
    result = continue_pipeline(settings)
    assert result['status'] == 'current', result
    assert not any(r['role'] == 'track_router' for r in calls)
    components = [r['component'] for r in calls if r['role'] == 'event_curator']
    assert [len(c['messages']) for c in components] == [8, 40, 40, 40, 28]
    assert [m['id'] for c in components for m in c['messages']] == list(range(33, 189))
    for component in components:
        upper = component['messages'][-1]['id']
        assert component['track_cards'][0]['throughline'] == f'Through message {upper}'
        assert all(m['id'] <= upper for m in component['context_messages'])
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0] == 188
        assert list(store.conn.execute('SELECT * FROM pipeline_route_provenance ORDER BY raw_id')) == receipts


def frozen_offset_hold(settings, monkeypatch, *, upgrade=True, count=88):
    # Simulate the old planner and a published, pre-upgrade daytime producer.
    with monkeypatch.context() as old:
        old.setattr(recovery, 'aligned_prefix', lambda *args: None)
        if upgrade:
            old.setattr(p, 'runtime_revision', lambda: 'before-frame-alignment')
        calls = daytime_backlog(settings, monkeypatch, count=count)
        result = asyncio.run(p.advance(settings.database, include_recent=True))
        assert result['status'] == 'needs_repair' and result['reason'] == recovery.RANGE_ERROR
        assert not calls
        with Store(settings.database, read_only=True) as store:
            batch = dict(store.conn.execute('SELECT * FROM pipeline_batches WHERE id=?', (result['batch_id'],)).fetchone())
            original = json.loads(batch['input_json'])
            assert [m['id'] for m in original['routing_messages']] == list(range(33, 73))
    p.initialize(settings.database)
    return batch, calls


@pytest.mark.parametrize('upgrade,targeted', [(False, False), (True, False), (True, True)])
def test_continue_revalidates_only_the_untouched_offset_hold(settings, monkeypatch, upgrade, targeted):
    old, calls = frozen_offset_hold(settings, monkeypatch, upgrade=upgrade)
    db = settings.database
    client = TestClient(create_app(settings, token='test', live=True), headers={'Authorization': 'Bearer test'})
    status = client.get('/v1/pipeline/status').json()
    hold, = status['blocked_scopes']
    assert hold['check_route_alignment'] is True
    if upgrade:
        assert hold['repair_kind'] == 'runtime_contract'
    # Neither initialization nor scheduled work may replace the reservation.
    assert asyncio.run(p.advance(db, include_recent=True))['status'] == 'needs_repair'
    assert not calls
    with Store(db, read_only=True) as store:
        producer = store.conn.execute("SELECT * FROM pipeline_batches WHERE status='routed'").fetchone()
        before = list(store.conn.execute('SELECT * FROM pipeline_route_provenance ORDER BY raw_id'))
        assert store.conn.execute("SELECT status FROM pipeline_batches WHERE id=?", (old['id'],)).fetchone()[0] == 'needs_repair'
    if targeted:
        body = {'pending_id': status['pending_materials'][0]['id'], 'replan': False}
        resumed = client.post('/v1/pipeline/resume-pending', json=body).json()
        assert resumed['status'] == 'resumed' and not calls
        assert client.post('/v1/pipeline/resume-pending', json=body).status_code == 400
    assert continue_pipeline(settings)['status'] == 'current'
    assert [len(r['component']['messages']) for r in calls if r['role'] == 'event_curator'] == [8, 40, 8]
    assert not any(r['role'] == 'track_router' for r in calls)
    with Store(db, read_only=True) as store:
        retained = store.conn.execute('SELECT * FROM pipeline_batches WHERE id=?', (old['id'],)).fetchone()
        audit = json.loads(retained['result_json'])
        assert retained['status'] == 'superseded_repair' and retained['input_json'] == old['input_json']
        assert audit['recovery_action'] == 'align_route_frames' and audit['aligned_route_end'] == 40
        assert recovery.range_hold(audit['previous_result'])
        assert store.conn.execute('SELECT * FROM pipeline_batches WHERE id=?', (producer['id'],)).fetchone() == producer
        assert list(store.conn.execute('SELECT * FROM pipeline_route_provenance ORDER BY raw_id')) == before
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0] == 88
        assert not store.conn.execute("SELECT 1 FROM pipeline_pending_materials WHERE status IN ('open','running')").fetchone()
    calls.clear()
    assert continue_pipeline(settings)['status'] == 'current' and not calls
    with pytest.raises(Conflict):
        asyncio.run(recovery.rebuild(db, old['id'], 'REBUILD_PIPELINE_BATCH'))


def test_next_offset_after_confirmed_rebuild_keeps_the_published_event(settings, monkeypatch):
    old, calls = frozen_offset_hold(settings, monkeypatch, count=188)
    db = settings.database
    rebuilt = asyncio.run(recovery.rebuild(db, old['id'], 'REBUILD_PIPELINE_BATCH'))
    first = asyncio.run(p.advance(db, include_recent=True))
    assert first['batch_id'] == rebuilt['batch_id'] and first['processed_originals'] == 40
    with Store(db, read_only=True) as store:
        event = store.conn.execute('SELECT * FROM fact_events').fetchone()
        before = list(store.conn.execute('SELECT * FROM pipeline_route_provenance ORDER BY raw_id'))
    calls.clear()
    assert continue_pipeline(settings)['status'] == 'current'
    assert [len(r['component']['messages']) for r in calls if r['role'] == 'event_curator'] == [8, 40, 40, 28]
    assert not any(r['role'] == 'track_router' for r in calls)
    with Store(db, read_only=True) as store:
        assert store.conn.execute('SELECT * FROM fact_events WHERE item_id=?', (event['item_id'],)).fetchone() == event
        assert list(store.conn.execute('SELECT * FROM pipeline_route_provenance ORDER BY raw_id')) == before
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0] == 188


@pytest.mark.parametrize('damage', ['gap', 'missing_link', 'bad_link', 'scope', 'partial_job', 'hash',
                                    'budget', 'partial_exchange', 'wrong_snapshot'])
def test_offset_never_uses_an_unproved_or_oversized_frame(settings, monkeypatch, damage):
    from serein.deployment import save_settings
    db = settings.database
    calls = daytime_backlog(settings, monkeypatch, count=88, processed=33 if damage == 'partial_exchange' else 32)
    with Store(db) as store:
        if damage in ('gap', 'missing_link'):
            store.conn.execute('DELETE FROM pipeline_route_provenance WHERE raw_id=55')
            if damage == 'gap':
                store.conn.execute('DELETE FROM pipeline_routes WHERE raw_id=55')
        elif damage == 'bad_link':
            store.conn.execute("UPDATE pipeline_route_provenance SET route_json='{}' WHERE raw_id=55")
        elif damage == 'scope':
            store.conn.execute("UPDATE pipeline_batches SET scope='elsewhere' WHERE status='routed'")
        elif damage == 'partial_job':
            store.conn.execute("UPDATE pipeline_jobs SET output_json=NULL WHERE role='track_router:1'")
        elif damage == 'hash':
            row = store.conn.execute("SELECT * FROM pipeline_jobs WHERE role='track_router:1'").fetchone()
            request = json.loads(row['request_json'])
            proof = request['routing_frame']
            del proof['source_hashes']['55']
            proof['source_hashes_sha256'] = p.digest(encode(proof['source_hashes']))
            store.conn.execute('UPDATE pipeline_jobs SET request_json=? WHERE id=?', (encode(request), row['id']))
        elif damage == 'wrong_snapshot':
            store.conn.execute("""UPDATE pipeline_batches SET input_json=json_set(input_json,
                '$.routing_result.assignments[50].routing_role','routine') WHERE status='routed'""")
        elif damage == 'budget':
            save_settings(db, {'pipeline': {'max_input_chars': 100}})
        before = list(store.conn.execute('SELECT * FROM pipeline_route_provenance ORDER BY raw_id'))
    result = asyncio.run(p.advance(db, include_recent=True))
    assert result['status'] == 'needs_repair' and not calls
    with Store(db, read_only=True) as store:
        batch = json.loads(store.conn.execute("SELECT input_json FROM pipeline_batches WHERE status='needs_repair'").fetchone()[0])
        assert 'aligned_route_end' not in batch and 'routing_result' not in batch
        assert list(store.conn.execute('SELECT * FROM pipeline_route_provenance ORDER BY raw_id')) == before
        assert not store.conn.execute("SELECT 1 FROM raw_processing WHERE operation_id<>'earlier'").fetchone()


@pytest.mark.parametrize('damage', ['processed', 'receipt', 'changed', 'downstream', 'components', 'reservation'])
def test_offset_hold_preserves_conflicts_and_allows_other_chats(settings, monkeypatch, damage):
    old, calls = frozen_offset_hold(settings, monkeypatch)
    db = settings.database
    with Store(db) as store:
        if damage == 'processed':
            store.conn.execute("INSERT INTO raw_processing VALUES (72,'other','settled')")
        elif damage == 'receipt':
            store.conn.execute("INSERT INTO fact_event_settlement_operations VALUES (?,'hash','{}','2025-01-01')", (old['id'],))
        elif damage == 'changed':
            store.conn.execute("UPDATE raw_events SET text='changed' WHERE id=72")
        elif damage == 'downstream':
            store.conn.execute("INSERT INTO pipeline_jobs VALUES (?,?,'event_curator:0','{}','{}')",
                               (old['id'] + ':event_curator:0', old['id']))
        elif damage == 'components':
            store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?',
                               (encode({**json.loads(old['input_json']), 'components': []}), old['id']))
        else:
            store.conn.execute("UPDATE pipeline_pending_materials SET source_ids_json='[33,34]'")
        def snapshot():
            return [list(store.conn.execute(sql, (old['id'],))) for sql in (
                'SELECT * FROM pipeline_batches WHERE id=?', 'SELECT * FROM pipeline_jobs WHERE batch_id=?',
                'SELECT * FROM pipeline_pending_materials WHERE batch_id=?')]
        before = snapshot()
        ingest(settings)  # second session
        result = continue_pipeline(settings)
        assert result['status'] == 'needs_repair' and result['events'] == 1
        assert snapshot() == before
        assert all(r['batch_id'] != old['id'] for r in calls)
        assert store.conn.execute('SELECT count(*) FROM raw_processing WHERE raw_id BETWEEN 33 AND 88').fetchone()[0] == (damage == 'processed')


def test_offset_replacement_and_reservation_release_roll_back_together(settings, monkeypatch):
    old, calls = frozen_offset_hold(settings, monkeypatch)
    db = settings.database
    with Store(db) as store:
        def snapshot():
            return [list(store.conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')) for table in (
                'pipeline_batches', 'pipeline_pending_materials', 'pipeline_jobs', 'pipeline_routes',
                'pipeline_route_provenance', 'raw_events', 'raw_processing', 'fact_events')]
        before = snapshot()
        store.conn.execute("""CREATE TRIGGER abort_alignment BEFORE UPDATE ON pipeline_pending_materials
            WHEN NEW.status <> OLD.status BEGIN SELECT RAISE(ABORT,'interrupted release'); END""")
        with pytest.raises(sqlite3.IntegrityError, match='interrupted release'):
            asyncio.run(p.advance(db, include_recent=True, retry_repair=True))
        assert snapshot() == before and not calls
        store.conn.execute('DROP TRIGGER abort_alignment')
    assert continue_pipeline(settings)['status'] == 'current'


@pytest.mark.parametrize('damage', ['lost_link', 'lost_frame'])
def test_aligned_plan_cannot_fall_back_to_a_legacy_or_missing_receipt(settings, monkeypatch, damage):
    calls = daytime_backlog(settings, monkeypatch, count=88)
    batch = p.new_batch(settings.database, True)
    assert json.loads(batch['input_json'])['aligned_route_end'] == 40
    with Store(settings.database) as store:
        if damage == 'lost_link':
            store.conn.execute('DELETE FROM pipeline_route_provenance WHERE raw_id=34')
        else:
            store.conn.execute("""UPDATE pipeline_jobs SET request_json=json_remove(request_json,'$.routing_frame')
                WHERE role='track_router:0'""")
    result = asyncio.run(p.advance(settings.database, include_recent=True))
    assert result['status'] == 'needs_repair' and not calls


def test_missing_cache_cannot_turn_a_range_recheck_into_an_implicit_reroute(settings, monkeypatch):
    old, calls = frozen_offset_hold(settings, monkeypatch, upgrade=False)
    with Store(settings.database) as store:
        # No separate load_tracks error to stop an accidental fresh Router call.
        store.conn.execute("UPDATE pipeline_batches SET input_json=json_remove(input_json,'$.routing_evidence_error') "
                           "WHERE id=?", (old['id'],))
        store.conn.execute('DELETE FROM pipeline_route_provenance')
        store.conn.execute('DELETE FROM pipeline_routes')
        pending_id = store.conn.execute('SELECT id FROM pipeline_pending_materials').fetchone()[0]
    with pytest.raises(Conflict, match='待办已保留'):
        p.pending_materials.resume(settings.database, pending_id)
    result = continue_pipeline(settings)
    assert result['status'] == 'needs_repair' and not calls


def test_frame_hint_uses_provenance_and_index_even_after_upgrade(settings):
    db = settings.database
    p.initialize(db)
    with Store(db) as store:
        conn = store.conn
        conn.execute('DROP INDEX pipeline_router_frame_end')
        conn.execute("INSERT INTO pipeline_jobs VALUES ('old','other','track_router:0','{',NULL)")
        conn.execute("INSERT INTO pipeline_route_provenance VALUES (40,'p','{}')")
        for j in range(recovery.MAX_HISTORY_JOBS + 1):
            header = {'routing_frame': {'source_message_ids': [40*j + 1, 40*j + 40]}}
            role = f'track_router:{j}'
            conn.execute("INSERT INTO pipeline_jobs VALUES (?,'p',?,?,NULL)", ('p:'+role, role, encode(header)))
        recovery.initialize(conn)
        plan = conn.execute('EXPLAIN QUERY PLAN ' + recovery._NEXT_FRAME, (40, 40)).fetchall()
        assert any('SEARCH pipeline_jobs' in r[3] and 'pipeline_router_frame_end' in r[3] for r in plan)
        assert not any('TEMP B-TREE' in r[3] for r in plan)
        assert not recovery._crosses_frame(conn, [40])
        # A malformed later frame must not hide a crossing when the cache has holes.
        conn.execute("""UPDATE pipeline_jobs SET request_json=json_set(request_json,
            '$.routing_frame.source_message_ids[0]',38) WHERE id='p:track_router:2'""")
        assert recovery._any_crossing_job(conn, [40])
        conn.execute("UPDATE pipeline_jobs SET request_json='{' WHERE id='p:track_router:1'")
        assert recovery._crosses_frame(conn, [40])
    with pytest.raises(p.RoutingRecoveryError, match='bounded job recovery limit'):
        p.router_jobs(db, {'id': 'p'}, limit=recovery.MAX_HISTORY_JOBS)


def test_replay_batches_hash_reads_and_compares_large_frame_once(settings, monkeypatch):
    from serein.compat.raw_archive import raw_archive
    raw_archive(settings).ingest([
        {'source_event_id': str(i), 'session_id': 'long', 'role': 'user' if i < 402 else 'assistant',
         'text': f'part {i}', 'created_at': '2025-01-01T00:00:00Z'}
        for i in range(1, 403)], source='test')
    _, data = freeze(settings)
    routed = history(settings, data)
    reads, signatures = [], []
    connect = sqlite3.connect

    class CountingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if 'FROM raw_events WHERE id IN' in sql and 'event_hash' in sql:
                reads.append(len(args[0]))
            return super().execute(sql, *args, **kwargs)

    def counted(value):
        if isinstance(value, dict) and set(value) == {'messages', 'assignments', 'tracks', 'next_track_ordinal'}:
            signatures.append(len(value['messages']))
        return encode(value)

    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: connect(*a, factory=CountingConnection, **kw))
    monkeypatch.setattr(recovery, 'encode', counted)
    assert p.cached_route_result(settings.database, data)['assignments'] == routed['assignments']
    assert reads == [400, 2] and signatures == [402]
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET event_hash='changed' WHERE id=402")
    with pytest.raises(p.RoutingRecoveryError, match='source hash changed'):
        p.cached_route_result(settings.database, data)


def test_track_candidates_share_replay_only_inside_one_snapshot(settings, monkeypatch):
    ingest(settings)
    _, data = freeze(settings)

    async def two_cards(role, request):
        out = output_for(role, request)
        out['message_assignments'][1]['primary_track_ref'] = 'new:2'
        out['track_updates'].append({**out['track_updates'][0], 'track_ref': 'new:2'})
        return out

    routed = history(settings, data, runner=two_cards)
    for card in routed['tracks']:
        move_card(settings, {'tracks': [card]})
    ingest(settings, 2)
    replay, calls = recovery._frames, []

    def count(*args, **kwargs):
        calls.append(args[1]['id'])
        return replay(*args, **kwargs)

    monkeypatch.setattr(recovery, '_frames', count)
    with Store(settings.database) as store:
        with store.transaction(immediate=True):
            cards, _ = p.track_state.load_tracks(store, 'test', 'books', 3, p.task_message)
            assert len(cards) == 2 and calls == ['route:synthetic']
        store.conn.execute("UPDATE raw_events SET event_hash='changed' WHERE id=2")
        with store.transaction(immediate=True), pytest.raises(p.RoutingRecoveryError, match='source hash changed'):
            p.track_state.load_tracks(store, 'test', 'books', 3, p.task_message)
        assert calls == ['route:synthetic'] * 2


def test_recent_context_keeps_last_six_eligible_in_input_order():
    prior = [dict(id=i, created_at=f'2025-01-01T00:{i%4:02}:00Z') for i in range(1, 201)]
    first = dict(id=199, created_at='2025-01-01T00:01:00Z')
    assert [m['id'] for m in p.router_recent(prior, [first])] == [188, 189, 192, 193, 196, 197]


def test_replay_still_rejects_malformed_hash_map_in_later_job(settings, monkeypatch):
    daytime_backlog(settings, monkeypatch, count=88, processed=0)
    db = settings.database
    data = json.loads(p.new_batch(db, True)['input_json'])
    assert data['routing_messages'][-1]['id'] == 40
    with Store(db) as store:
        row = store.conn.execute("SELECT * FROM pipeline_jobs WHERE role='track_router:2'").fetchone()
        request = json.loads(row['request_json'])
        request['routing_frame'].update(source_hashes=[], source_hashes_sha256=p.digest(encode([])))
        store.conn.execute('UPDATE pipeline_jobs SET request_json=? WHERE id=?', (encode(request), row['id']))
    with pytest.raises(p.RoutingRecoveryError, match='source hashes'):
        p.cached_route_result(db, data)


def test_dense_crossings_reuse_head_only_during_planning(settings, monkeypatch):
    from serein.compat.raw_archive import raw_archive
    raw_archive(settings).ingest([
        {'source_event_id': str(i), 'session_id': 'dense', 'role': 'user' if i % 2 else 'assistant',
         'text': f'plan {i:03}', 'created_at': '2025-01-01T00:00:00Z'}
        for i in range(1, 113)], source='test')
    db = settings.database
    p.initialize(db)
    with Store(db, read_only=True) as store:
        messages = [p.task_message(r) for r in store.conn.execute('SELECT * FROM raw_events ORDER BY id')]
    data = dict(contract=p.CONTRACT, runtime_revision=p.runtime_revision(), routing_messages=messages,
                input_policy={'max_input_chars': 28 * len('plan 001')}, scope=p.track_state.scope_for('test', 'dense'),
                tracks=[], next_track_ordinal=1, recent=[], day='2025-01-01')
    history(settings, data)
    replay, calls = recovery._frames, []

    def count(*args, **kwargs):
        calls.append(kwargs.get('require_complete', False))
        return replay(*args, **kwargs)

    monkeypatch.setattr(recovery, '_frames', count)
    for i in range(4):
        calls.clear()
        batch = p.new_batch(db, True)
        plan = json.loads(batch['input_json'])
        ids = [m['id'] for m in plan['messages']]
        assert ids == list(range(i*28+1, i*28+29))
        # One replay at planning time, even when both alignment and the
        # historical candidate need it. Recheck on the next DB snapshot.
        assert calls == [i < 3]
        routed = p.cached_route_result(db, plan)
        assert calls == [i < 3, i < 3]
        p.save_routing_snapshot(db, batch, plan, routed)
        component, = plan['components']
        skip = dict(events=[], hard_skips=[], defer_source_message_ids=[], skip_source_message_ids=ids)
        assert p.settle(db, batch, plan, routed, [(component, skip, [])])['processed_originals'] == 28
    assert p.new_batch(db, True) is None
