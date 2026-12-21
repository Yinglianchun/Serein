"""Explicit failed-batch recovery against synthetic archives only."""
import asyncio
import json
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from test_public_features import settings, synthetic_runner, output_for
from serein.api.http import create_app
from serein.compat.raw_archive import raw_archive
from serein.core.store import Store, encode, Conflict
from serein.deployment import save_settings, read_settings
from serein.extensions import pipeline as p, pipeline_recovery as recovery
from serein.extensions import pipeline_pending as pending, pipeline_groups as groups


def short_output(role, request):
    if role == 'event_writer':
        request = {**request, 'messages': [{**m, 'content': m['content'][:60]} for m in request['messages']]}
    return output_for(role, request)


async def short_runner(role, request):
    return short_output(role, request)


def isolated_failed(settings,*,units=2,both=False):
    seed(settings,count=units+1,size=1500,session='isolated-recovery')
    boundary=units*2
    async def run(role,request):
        output=short_output(role,request)
        if role=='track_router':
            template=output['track_updates'][0]
            output['track_updates']=[{**template,'track_ref':'new:'+str(i),'subject':'Independent '+str(i)} for i in (1,2)]
            for row in output['message_assignments']:
                row['primary_track_ref']='new:1' if row['source_message_id']<=boundary else 'new:2'
        if role=='event_writer' and (both or min(m['id'] for m in request['messages'])<=boundary):output.pop('title')
        return output
    for _ in range(3):result=asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    assert result['status']=='retained'
    with Store(settings.database,read_only=True) as store:
        items=pending.entries(store.conn)
        item=next(i for i in items if i['source_ids'][0]==1)
        parent=store.conn.execute("SELECT id FROM pipeline_batches WHERE json_extract(input_json,'$.isolated_groups') IS NOT NULL").fetchone()[0]
        saved=[dict(r) for r in store.conn.execute('SELECT * FROM fact_events ORDER BY item_id')]
    return parent,item,saved


def finish_recovery(settings):
    calls=[]
    async def run(role,request):
        calls.append((role,request['batch_id']))
        return short_output(role,request)
    for _ in range(12):
        result=asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
        if result['status']=='current':return calls
        assert result['status']=='processed',result
    pytest.fail('Recovery did not reach a terminal queue')


@pytest.mark.parametrize('action,upgrade',[
    ('replan',False),('replan',True),('rebuild',True),('rebatch',False),('rebatch',True),
    ('parent_rebuild',True),('parent_rebatch',False),('skip',False),('parent_skip',False),
])
def test_isolated_recovery_preserves_committed_sibling_and_source_ownership(settings,monkeypatch,action,upgrade):
    parent,item,saved=isolated_failed(settings)
    if upgrade:
        monkeypatch.setattr(p,'runtime_revision',lambda:'synthetic-runtime-upgrade')
        p.initialize(settings.database)
    target=parent if action.startswith('parent_') else item['batch_id']
    client=TestClient(create_app(settings,token='synthetic',live=True),headers={'Authorization':'Bearer synthetic'})
    with Store(settings.database,read_only=True) as store:
        before=[tuple(r) for r in store.conn.execute('SELECT id,status,input_json,result_json FROM pipeline_batches ORDER BY rowid')]
        ledger=[tuple(r) for r in store.conn.execute('SELECT * FROM pipeline_job_failures')]
    preview=client.post('/v1/pipeline/recovery-preview',json={'batch_id':target,'max_input_chars':2000})
    assert preview.status_code==200,preview.text
    assert preview.json()['originals']==4 and preview.json()['batches']==2
    with Store(settings.database,read_only=True) as store:
        assert before==[tuple(r) for r in store.conn.execute('SELECT id,status,input_json,result_json FROM pipeline_batches ORDER BY rowid')]
    kind=action.removeprefix('parent_')
    if kind=='replan':
        path='/v1/pipeline/resume-pending';body={'pending_id':item['id'],'replan':True};expected='resumed'
    elif kind=='rebuild':
        path='/v1/pipeline/rebuild';body={'batch_id':target,'confirm':'REBUILD_PIPELINE_BATCH'};expected='rebuilt'
    elif kind=='rebatch':
        path='/v1/pipeline/rebatch';body={'batch_id':target,'confirm':'REBATCH_PIPELINE_BATCH','max_input_chars':2000};expected='rebatched'
    else:
        path='/v1/pipeline/skip-batch';body={'batch_id':target,'confirm':'SKIP_PIPELINE_BATCH'};expected='skipped_batch'
    response=client.post(path,json=body)
    assert response.status_code==200,response.text
    assert response.json()['status']==expected,response.text
    with Store(settings.database,read_only=True) as store:
        batch_count=store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]
        assert store.conn.execute('SELECT status FROM pipeline_batches WHERE id=?',(parent,)).fetchone()[0]=='superseded_repair'
        assert ledger==[tuple(r) for r in store.conn.execute('SELECT * FROM pipeline_job_failures')]
    assert client.post(path,json=body).status_code==400
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]==batch_count
    calls=finish_recovery(settings)
    assert not any(batch==item['batch_id'] for _,batch in calls)
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==6
        assert [dict(store.conn.execute('SELECT * FROM fact_events WHERE item_id=?',(old['item_id'],)).fetchone()) for old in saved]==saved
        assert store.conn.execute("SELECT count(*) FROM fact_events WHERE status='active'").fetchone()[0]==(1 if kind=='skip' else 2)
        assert store.conn.execute('SELECT count(DISTINCT origin_id)=count(*) FROM fact_events').fetchone()[0]


def test_isolated_recovery_detachment_and_replacement_rollback_together(settings,monkeypatch):
    parent,item,saved=isolated_failed(settings)
    with Store(settings.database,read_only=True) as store:
        before=[tuple(r) for r in store.conn.execute('SELECT id,status,input_json,result_json FROM pipeline_batches ORDER BY rowid')]
    real=groups.detach_for_recovery
    def interrupt(*args):
        real(*args)
        raise OSError('Synthetic interruption after queue detachment')
    monkeypatch.setattr(groups,'detach_for_recovery',interrupt)
    with pytest.raises(OSError):pending.resume(settings.database,item['id'],replan=True)
    with Store(settings.database,read_only=True) as store:
        assert before==[tuple(r) for r in store.conn.execute('SELECT id,status,input_json,result_json FROM pipeline_batches ORDER BY rowid')]
        assert store.conn.execute('SELECT status FROM pipeline_pending_materials WHERE id=?',(item['id'],)).fetchone()[0]=='open'
    monkeypatch.setattr(groups,'detach_for_recovery',real)
    pending.resume(settings.database,item['id'],replan=True)
    finish_recovery(settings)


def test_isolated_child_recovery_cannot_overtake_an_earlier_retained_group(settings):
    parent,item,_=isolated_failed(settings,both=True)
    with Store(settings.database,read_only=True) as store:
        later=next(i for i in pending.entries(store.conn) if i['source_ids'][0]>1)
    with pytest.raises(Conflict):pending.resume(settings.database,later['id'],replan=True)
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT status FROM pipeline_batches WHERE id=?',(parent,)).fetchone()[0]=='paused_failure'
    pending.resume(settings.database,item['id'],replan=True)
    with pytest.raises(Conflict):recovery.recovery_preview(settings.database,later['batch_id'])


@pytest.mark.parametrize('both',[False,True])
def test_isolated_parent_explicit_retry_is_atomic_and_reuses_successful_work(settings,both):
    parent,item,saved=isolated_failed(settings,both=both)
    with Store(settings.database,read_only=True) as store:
        accepted=[tuple(r) for r in store.conn.execute('SELECT id,output_json FROM pipeline_jobs WHERE output_json IS NOT NULL ORDER BY id')]
    assert p.retry_batch(settings.database,parent)['status']=='resumed'
    with pytest.raises(Conflict):p.retry_batch(settings.database,parent)
    calls=finish_recovery(settings)
    assert all(role=='event_writer' for role,_ in calls)
    assert len(calls)==(2 if both else 1)
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==6
        assert all(tuple(store.conn.execute('SELECT id,output_json FROM pipeline_jobs WHERE id=?',(r[0],)).fetchone())==r for r in accepted)
        assert [dict(store.conn.execute('SELECT * FROM fact_events WHERE item_id=?',(old['item_id'],)).fetchone()) for old in saved]==saved


def test_isolated_parent_retry_rolls_back_all_children_on_interruption(settings,monkeypatch):
    parent,item,_=isolated_failed(settings,both=True)
    with Store(settings.database,read_only=True) as store:
        before=[tuple(r) for r in store.conn.execute('SELECT id,status,result_json FROM pipeline_batches ORDER BY rowid')]
        attempts=store.conn.execute('SELECT count(*) FROM pipeline_attempts').fetchone()[0]
        ledger=[tuple(r) for r in store.conn.execute('SELECT * FROM pipeline_job_failures ORDER BY job_id')]
    real=groups.now;number=0
    def interrupt():
        nonlocal number
        number+=1
        if number==3:raise OSError('Synthetic interruption during multi-group retry')
        return real()
    monkeypatch.setattr(groups,'now',interrupt)
    with pytest.raises(OSError):p.retry_batch(settings.database,parent)
    with Store(settings.database,read_only=True) as store:
        assert before==[tuple(r) for r in store.conn.execute('SELECT id,status,result_json FROM pipeline_batches ORDER BY rowid')]
        assert attempts==store.conn.execute('SELECT count(*) FROM pipeline_attempts').fetchone()[0]
        assert ledger==[tuple(r) for r in store.conn.execute('SELECT * FROM pipeline_job_failures ORDER BY job_id')]


def test_isolated_rebatch_replays_a_committed_chunk_after_process_cancellation(settings,monkeypatch):
    parent,item,saved=isolated_failed(settings)
    replacements=asyncio.run(recovery.recover_batch(settings.database,item['batch_id'],'rebatch','REBATCH_PIPELINE_BATCH',2000))
    real=p.settle;interrupted=False
    def interrupt(*args,**kwargs):
        nonlocal interrupted
        result=real(*args,**kwargs)
        if not interrupted:
            interrupted=True
            raise asyncio.CancelledError('Synthetic process cancellation after commit')
        return result
    monkeypatch.setattr(p,'settle',interrupt)
    with pytest.raises(asyncio.CancelledError):asyncio.run(p.advance(settings.database,include_recent=True,runner=short_runner))
    finish_recovery(settings)
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==6
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==3
        assert store.conn.execute('SELECT count(DISTINCT origin_id)=count(*) FROM fact_events').fetchone()[0]
        assert [dict(store.conn.execute('SELECT * FROM fact_events WHERE item_id=?',(old['item_id'],)).fetchone()) for old in saved]==saved


def test_first_batch_eligibility_rejects_tracks_that_split_a_reply_envelope(settings,monkeypatch):
    seed(settings,count=2,size=50,session='split-envelope')
    real=groups.freeze;observed=[]
    def freeze(database,batch,data):
        observed.append(real(database,batch,data))
        raise asyncio.CancelledError()
    monkeypatch.setattr(groups,'freeze',freeze)
    async def route(role,request):
        assert role=='track_router'
        output=output_for(role,request);template=output['track_updates'][0]
        output['track_updates']=[{**template,'track_ref':'new:'+str(i)} for i in (1,2)]
        for row in output['message_assignments']:row['primary_track_ref']='new:1' if row['source_message_id']%2 else 'new:2'
        return output
    with pytest.raises(asyncio.CancelledError):asyncio.run(p.advance(settings.database,include_recent=True,runner=route))
    assert observed==[False]


@pytest.mark.parametrize('action',['replan','rebuild','rebatch'])
def test_isolated_recovery_keeps_later_same_chat_routing_history_usable(settings,monkeypatch,action):
    parent,item,_=isolated_failed(settings)
    if action=='replan':pending.resume(settings.database,item['id'],replan=True)
    elif action=='rebatch':asyncio.run(recovery.recover_batch(settings.database,item['batch_id'],'rebatch','REBATCH_PIPELINE_BATCH',2000))
    else:
        monkeypatch.setattr(p,'runtime_revision',lambda:'synthetic-upgraded-runtime')
        p.initialize(settings.database)
        asyncio.run(recovery.rebuild(settings.database,item['batch_id'],'REBUILD_PIPELINE_BATCH'))
    finish_recovery(settings)
    seed(settings,start=6,count=1,size=100,session='isolated-recovery')
    finish_recovery(settings)
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==8


@pytest.mark.parametrize('upgrade',[False,True])
def test_completed_isolation_parent_keeps_deferred_child_replanning_legal(settings,monkeypatch,upgrade):
    seed(settings,count=2,size=100,session='terminal-isolation')
    async def run(role,request):
        out=short_output(role,request)
        if role=='track_router':
            template=out['track_updates'][0]
            out['track_updates']=[{**template,'track_ref':'new:'+str(i)} for i in (1,2)]
            for row in out['message_assignments']:row['primary_track_ref']='new:1' if row['source_message_id']<=2 else 'new:2'
        if role=='event_writer' and min(m['id'] for m in request['messages'])==1:
            return {'evidence_sufficient':False,'self_review':{}}
        return out
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    assert result['status']=='processed' and result['events']==1 and result['pending']==2
    with Store(settings.database,read_only=True) as store:
        item=pending.entries(store.conn)[0]
        receipt=json.loads(store.conn.execute('SELECT result_json FROM pipeline_batches WHERE id=?',(item['batch_id'],)).fetchone()[0])['isolation_receipt']
        saved=[dict(r) for r in store.conn.execute('SELECT * FROM fact_events')]
    if upgrade:monkeypatch.setattr(p,'runtime_revision',lambda:'synthetic-terminal-upgrade')
    pending.resume(settings.database,item['id'],replan=True)
    finish_recovery(settings)
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==4
        assert [dict(store.conn.execute('SELECT * FROM fact_events WHERE item_id=?',(old['item_id'],)).fetchone()) for old in saved]==saved
        assert json.loads(store.conn.execute('SELECT result_json FROM pipeline_batches WHERE id=?',(item['batch_id'],)).fetchone()[0])['isolation_receipt']==receipt


@pytest.mark.parametrize('action',['rebuild','skip'])
def test_parent_recovery_rolls_back_manifest_children_routes_and_sources_on_db_failure(settings,monkeypatch,action):
    parent,item,saved=isolated_failed(settings)
    monkeypatch.setattr(p,'runtime_revision',lambda:'synthetic-atomic-upgrade')
    p.initialize(settings.database)
    tables=('pipeline_batches','pipeline_pending_materials','pipeline_routes','pipeline_route_provenance','raw_processing','pipeline_job_failures')
    def snapshot():
        with Store(settings.database,read_only=True) as store:
            return {table:[tuple(r) for r in store.conn.execute('SELECT * FROM '+table+' ORDER BY rowid')] for table in tables}
    before=snapshot();real=recovery.now;number=0
    def fail():
        nonlocal number
        number+=1
        if number==(2 if action=='rebuild' else 3):raise OSError('Synthetic interrupted parent recovery transaction')
        return real()
    monkeypatch.setattr(recovery,'now',fail)
    with pytest.raises(OSError):recovery._rebuild(settings.database,parent,recovery_action='skip' if action=='skip' else None)
    assert snapshot()==before
    monkeypatch.setattr(recovery,'now',real)
    recovery._rebuild(settings.database,parent,recovery_action='skip' if action=='skip' else None)
    finish_recovery(settings)


def test_committed_recovery_survives_cancelled_response_and_duplicate_request(settings,monkeypatch):
    parent,item,saved=isolated_failed(settings)
    real=recovery._rebuild
    def cancel(*args,**kwargs):
        result=real(*args,**kwargs)
        raise asyncio.CancelledError('Synthetic lost response after replacement commit')
    monkeypatch.setattr(recovery,'_rebuild',cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(recovery.recover_batch(settings.database,item['batch_id'],'rebatch','REBATCH_PIPELINE_BATCH',2000))
    monkeypatch.setattr(recovery,'_rebuild',real)
    with Store(settings.database,read_only=True) as store:count=store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]
    with pytest.raises(Conflict):asyncio.run(recovery.recover_batch(settings.database,item['batch_id'],'rebatch','REBATCH_PIPELINE_BATCH',2000))
    with Store(settings.database,read_only=True) as store:assert count==store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]
    finish_recovery(settings)
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==6
        assert [dict(store.conn.execute('SELECT * FROM fact_events WHERE item_id=?',(old['item_id'],)).fetchone()) for old in saved]==saved


def seed(settings, start=0, count=4, size=2000, session='failed', tail=False):
    rows = [{'source_event_id': f'{session}-{i}', 'session_id': session,
             'role': 'user' if i % 2 == 0 else 'assistant', 'text': str(i % 10)*size,
             'created_at': f'2025-01-01T00:{i:02}:00Z', 'metadata': {'timestamp_source': 'import_time', 'runtime': session}}
            for i in range(start, start+count*2+int(tail))]
    raw_archive(settings).ingest(rows, source='synthetic')


def failed(settings, *, tail=False):
    save_settings(settings.database, {'pipeline': {'max_input_chars': 100000}})
    seed(settings, tail=tail)
    async def broken(role, request):
        if role == 'event_curator':
            raise OSError('Synthetic failed batch')
        return output_for(role, request)
    for _ in range(2):
        with pytest.raises(OSError):
            asyncio.run(p.advance(settings.database, include_recent=True, runner=broken))
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=broken))
    assert result['status'] == 'retained'
    return result['batch_id']


def rows(settings, table):
    with Store(settings.database, read_only=True) as store:
        return [tuple(row) for row in store.conn.execute('SELECT * FROM '+table+' ORDER BY rowid')]


def test_ignore_selected_exchanges_rebuilds_remaining_and_keeps_archive(settings):
    batch_id = failed(settings, tail=True)
    client = TestClient(create_app(settings, token='synthetic', live=True), headers={'Authorization': 'Bearer synthetic'})
    item, = client.get('/v1/pipeline/status').json()['pending_materials']
    path = '/v1/pipeline/pending/'+str(item['id'])
    detail = client.get(path).json()
    assert detail['ignore_units'] == [[1,2],[3,4],[5,6],[7,8]]
    originals, jobs = rows(settings, 'raw_events'), rows(settings, 'pipeline_jobs')
    body = {'pending_id': item['id'], 'batch_id': batch_id, 'ignore_source_ids': [3,4,7,8],
            'confirm': 'IGNORE_PIPELINE_ORIGINALS'}
    response = client.post('/v1/pipeline/resume-pending', json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['status'] == 'resumed' and result['ignored_originals'] == result['remaining_originals'] == 4
    assert rows(settings, 'pipeline_jobs') == jobs
    assert rows(settings, 'raw_events') == originals
    assert rows(settings, 'raw_processing') == [(i, batch_id, 'manual_ignore') for i in (3,4,7,8)]
    assert not rows(settings, 'pipeline_routes') and not rows(settings, 'pipeline_route_provenance')
    updated = client.get(path).json()
    assert updated['batch_id'] == result['batch_id'] and updated['status'] == 'running'
    assert [m['id'] for m in updated['messages']] == [1,2,5,6]
    assert 'ignore_units' not in updated
    assert client.post('/v1/pipeline/resume-pending', json=body).is_client_error
    calls = []
    async def run(role, request):
        if role == 'track_router':
            calls.append([m['id'] for m in request['messages']])
        return short_output(role, request)
    finished = asyncio.run(p.advance(settings.database, include_recent=True, runner=run))
    assert finished['processed_originals'] == 4 and finished['events'] == 1
    assert calls == [[1,2,5,6,9]]  # The unpaired tail remains parked.
    with Store(settings.database, read_only=True) as store:
        assert {r[0] for r in store.conn.execute('SELECT message_id FROM fact_event_sources')} == {
            'failed-0','failed-1','failed-4','failed-5'}
        assert not store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id=9').fetchone()
    seed(settings, start=9, count=0, tail=True)
    upcoming = json.loads(p.new_batch(settings.database, True)['input_json'])
    assert [m['id'] for m in upcoming['messages']] == [9,10]
    assert [m['id'] for m in upcoming['recent']] == [1,2,5,6]


def test_ignore_requires_complete_current_selection_and_explicit_consent(settings):
    batch_id = failed(settings, tail=True)
    client = TestClient(create_app(settings, token='synthetic', live=True), headers={'Authorization': 'Bearer synthetic'})
    item, = client.get('/v1/pipeline/status').json()['pending_materials']
    body = {'pending_id': item['id'], 'batch_id': batch_id, 'ignore_source_ids': [1,2],
            'confirm': 'IGNORE_PIPELINE_ORIGINALS'}
    tables = ('pipeline_batches','pipeline_pending_materials','pipeline_routes','raw_processing')
    before = [rows(settings, table) for table in tables]
    for changes in [{'ignore_source_ids': ids} for ids in (None, [], [True,2], [1,1,2], [1], [7,8,9],
                                                          [11,12], list(range(1,9)))] + [
            {'pending_id': 20}, {'batch_id': 'missing'}, {'replan': True}, {'confirm': 'SKIP_PIPELINE_BATCH'}]:
        assert client.post('/v1/pipeline/resume-pending', json={**body, **changes}).is_client_error
        assert [rows(settings, table) for table in tables] == before
    for key in ('batch_id','ignore_source_ids','confirm'):
        assert client.post('/v1/pipeline/resume-pending', json={k:v for k,v in body.items() if k != key}).is_client_error
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET text='changed synthetic value' WHERE id=3")
    assert 'ignore_units' not in client.get('/v1/pipeline/pending/'+str(item['id'])).json()
    assert client.post('/v1/pipeline/resume-pending', json=body).is_client_error
    assert [rows(settings, table) for table in tables] == before


def test_ignore_isolated_failure_leaves_committed_sibling_intact(settings):
    parent, item, saved = isolated_failed(settings)
    client = TestClient(create_app(settings, token='synthetic', live=True), headers={'Authorization': 'Bearer synthetic'})
    assert client.get('/v1/pipeline/pending/'+str(item['id'])).json()['ignore_units'] == [[1,2],[3,4]]
    body = {'pending_id': item['id'], 'batch_id':item['batch_id'], 'ignore_source_ids':[1,2],
            'confirm':'IGNORE_PIPELINE_ORIGINALS'}
    response=client.post('/v1/pipeline/resume-pending',json=body)
    assert response.status_code==200,response.text
    assert response.json()['remaining_originals']==2
    finish_recovery(settings)
    with Store(settings.database,read_only=True) as store:
        assert [dict(store.conn.execute('SELECT * FROM fact_events WHERE item_id=?',(old['item_id'],)).fetchone())
                for old in saved]==saved
        assert [tuple(r) for r in store.conn.execute('SELECT raw_id,outcome FROM raw_processing ORDER BY raw_id')]==[
            (1,'manual_ignore'),(2,'manual_ignore'),(3,'settled'),(4,'settled'),(5,'settled'),(6,'settled')]


def test_ignore_cannot_invalidate_another_failed_group(settings):
    parent, item, _ = isolated_failed(settings, both=True)
    client = TestClient(create_app(settings, token='synthetic', live=True), headers={'Authorization':'Bearer synthetic'})
    path = '/v1/pipeline/pending/'+str(item['id'])
    body = {'pending_id':item['id'], 'batch_id':item['batch_id'], 'ignore_source_ids':[1,2],
            'confirm':'IGNORE_PIPELINE_ORIGINALS'}
    before = rows(settings, 'pipeline_batches')
    assert 'ignore_units' not in client.get(path).json()
    assert client.post('/v1/pipeline/resume-pending', json=body).is_client_error
    assert rows(settings, 'pipeline_batches') == before


def test_ignore_trailing_reply_restores_previous_track_before_rerouting(settings):
    seed(settings, count=1, size=20)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=short_runner))['events']==1
    previous=rows(settings,'pipeline_tracks')
    seed(settings,start=2,count=2,size=20)
    async def broken(role, request):
        if role=='event_curator':
            raise OSError('Synthetic interrupted extension')
        return short_output(role,request)
    for _ in range(2):
        with pytest.raises(OSError):
            asyncio.run(p.advance(settings.database,include_recent=True,runner=broken))
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=broken))
    assert result['status']=='retained'
    assert json.loads(rows(settings,'pipeline_tracks')[0][2])['recent_source_message_ids']==[6]
    client=TestClient(create_app(settings,token='synthetic',live=True),headers={'Authorization':'Bearer synthetic'})
    item,=client.get('/v1/pipeline/status').json()['pending_materials']
    body={'pending_id':item['id'],'batch_id':item['batch_id'],'ignore_source_ids':[5,6],
          'confirm':'IGNORE_PIPELINE_ORIGINALS'}
    response=client.post('/v1/pipeline/resume-pending',json=body)
    assert response.status_code==200,response.text
    assert rows(settings,'pipeline_tracks')==previous
    finish_recovery(settings)
    assert json.loads(rows(settings,'pipeline_tracks')[0][2])['recent_source_message_ids']==[4]


def test_ignore_respects_other_curator_reads_and_changed_envelopes(settings):
    batch_id = failed(settings)
    client = TestClient(create_app(settings, token='synthetic', live=True), headers={'Authorization':'Bearer synthetic'})
    item, = client.get('/v1/pipeline/status').json()['pending_materials']
    path = '/v1/pipeline/pending/'+str(item['id'])
    body = {'pending_id':item['id'], 'batch_id':batch_id, 'ignore_source_ids':[1,2],
            'confirm':'IGNORE_PIPELINE_ORIGINALS'}
    assert client.get(path).json()['ignore_units'][0] == [1,2]
    with Store(settings.database) as store:
        store.conn.execute("INSERT INTO pipeline_batches(id,scope,input_json,status) VALUES ('other','elsewhere','{}','waiting_materials')")
        store.conn.execute("INSERT INTO pipeline_jobs VALUES ('other-job','other','event_curator:0','{}',?)",
                           (encode({'context_request':{'pending_material_id':item['id']}}),))
    assert 'ignore_units' not in client.get(path).json()
    assert client.post('/v1/pipeline/resume-pending', json=body).is_client_error
    with Store(settings.database) as store:
        store.conn.execute("UPDATE pipeline_batches SET status='superseded_repair' WHERE id='other'")
        store.conn.execute("UPDATE raw_events SET metadata_json=json_set(metadata_json,'$.proactive',1) WHERE id=2")
    assert 'ignore_units' not in client.get(path).json()
    assert client.post('/v1/pipeline/resume-pending', json=body).is_client_error
    assert not rows(settings, 'raw_processing')


def test_skip_preserves_sources_jobs_events_and_allows_later_same_chat(settings):
    seed(settings, count=1, session='published')
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=short_runner))['events'] == 1
    existing = rows(settings, 'fact_events')
    batch_id = failed(settings, tail=True)
    jobs = rows(settings, 'pipeline_jobs')
    attempts = rows(settings, 'pipeline_attempts')
    originals = rows(settings, 'raw_events')
    preview = recovery.recovery_preview(settings.database, batch_id)
    assert preview['originals'] == 8 and preview['original_chars'] == 16000
    assert rows(settings, 'raw_events') == originals
    result = asyncio.run(recovery.recover_batch(settings.database, batch_id, 'skip', 'SKIP_PIPELINE_BATCH'))
    assert result['skipped_originals'] == 8
    assert rows(settings, 'raw_events') == originals
    assert rows(settings, 'pipeline_jobs') == jobs
    assert rows(settings, 'pipeline_attempts') == attempts
    assert rows(settings, 'fact_events') == existing
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute("SELECT count(*) FROM raw_processing WHERE outcome='manual_skip'").fetchone()[0] == 8
        assert store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id=11').fetchone() is None
    # The pending user tail was excluded from skipping and still pairs with its reply.
    raw_archive(settings).ingest([{'source_event_id': 'failed-9', 'session_id': 'failed', 'role': 'assistant',
        'text': 'A new complete answer', 'created_at': '2025-01-01T00:09:00Z', 'metadata': {'runtime': 'failed'}}], source='synthetic')
    later = asyncio.run(p.advance(settings.database, include_recent=True, runner=short_runner))
    assert later['status'] == 'processed' and later['processed_originals'] == 2
    with pytest.raises(Conflict):
        asyncio.run(recovery.recover_batch(settings.database, batch_id, 'skip', 'SKIP_PIPELINE_BATCH'))


def test_rebatch_freezes_smaller_scoped_inputs_and_loads_prefix_state_in_order(settings):
    batch_id = failed(settings)
    jobs = rows(settings, 'pipeline_jobs')
    originals = rows(settings, 'raw_events')
    seed(settings, start=8, count=1, size=30)
    preview = recovery.recovery_preview(settings.database, batch_id, 5000)
    assert preview['batches'] == 4 and preview['batch_chars'] == [4000]*4
    result = asyncio.run(recovery.recover_batch(settings.database, batch_id, 'rebatch', 'REBATCH_PIPELINE_BATCH', 5000))
    assert result['batches'] == 4
    assert rows(settings, 'pipeline_jobs') == jobs
    assert rows(settings, 'raw_events')[:8] == originals
    assert read_settings(settings.database)['pipeline']['max_input_chars'] == 100000
    calls = []
    async def run(role, request):
        if role == 'track_router':
            calls.append(request)
            assert max((key for card in request['active_tracks'] for key in card.get('recent_source_message_ids', [])), default=0) < request['messages'][0]['id']
        return short_output(role, request)
    for index, key in enumerate(result['batch_ids']):
        selected = p.new_batch(settings.database, True)
        assert selected['id'] == key
        data = json.loads(selected['input_json'])
        assert data['input_policy']['max_input_chars'] == 5000
        assert data['input_policy']['curator_summary_first'] is True
        assert [m['id'] for m in data['messages']] == [index*2+1, index*2+2]
        assert asyncio.run(p.advance(settings.database, include_recent=True, runner=run))['status'] == 'processed'
    assert len(calls) == 4 and calls[1]['active_tracks']
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing WHERE raw_id<=8').fetchone()[0] == 8
        assert store.conn.execute('SELECT count(*) FROM raw_processing WHERE raw_id>8').fetchone()[0] == 0
    assert asyncio.run(p.advance(settings.database, include_recent=True, runner=run))['processed_originals'] == 2


def test_single_oversized_exchange_cannot_pretend_to_be_rebatched(settings):
    save_settings(settings.database, {'pipeline': {'max_input_chars': 100000}})
    seed(settings, count=1, size=28630)
    p.initialize(settings.database)
    batch = p.new_batch(settings.database, True)
    preview = recovery.recovery_preview(settings.database, batch['id'], 4000)
    assert preview['batches'] == 1 and preview['oversized_batches'] == 1 and not preview['can_rebatch']
    before = rows(settings, 'pipeline_batches')
    with pytest.raises(ValueError, match='无法把本批拆成'):
        asyncio.run(recovery.recover_batch(settings.database, batch['id'], 'rebatch', 'REBATCH_PIPELINE_BATCH', 4000))
    assert rows(settings, 'pipeline_batches') == before
    assert rows(settings, 'raw_processing') == []


def test_rebatching_a_child_keeps_its_replacements_before_existing_later_children(settings):
    batch_id = failed(settings)
    first = asyncio.run(recovery.recover_batch(settings.database, batch_id, 'rebatch', 'REBATCH_PIPELINE_BATCH', 9000))
    assert first['batches'] == 2
    second = asyncio.run(recovery.recover_batch(settings.database, first['batch_ids'][0], 'rebatch', 'REBATCH_PIPELINE_BATCH', 5000))
    for key in [*second['batch_ids'], first['batch_ids'][1]]:
        assert p.new_batch(settings.database, True)['id'] == key
        assert asyncio.run(p.advance(settings.database, include_recent=True, runner=short_runner))['status'] == 'processed'


def test_recovery_auth_confirmation_limits_and_running_lease(settings):
    batch_id = failed(settings)
    client = TestClient(create_app(settings, token='synthetic', live=True))
    body = {'batch_id': batch_id, 'confirm': 'SKIP_PIPELINE_BATCH'}
    assert client.post('/v1/pipeline/skip-batch', json=body).status_code == 401
    client.headers['Authorization'] = 'Bearer synthetic'
    assert client.post('/v1/pipeline/recovery-preview', json={'batch_id': batch_id}).json()['originals'] == 8
    assert client.post('/v1/pipeline/skip-batch', json={'batch_id': batch_id}).status_code == 400
    for limit in (True, 0, 100001, '5000'):
        assert client.post('/v1/pipeline/rebatch', json={'batch_id': batch_id, 'confirm': 'REBATCH_PIPELINE_BATCH', 'max_input_chars': limit}).status_code == 400
    with Store(settings.database) as store:
        store.conn.execute("UPDATE background_state SET value_json=? WHERE name='work:pipeline'",
                           (encode({'id': 'pipeline', 'status': 'running', 'run_id': 'other', 'lease_until': time.time()+60}),))
    assert client.post('/v1/pipeline/skip-batch', json=body).json()['status'] == 'busy'
    assert rows(settings, 'raw_processing') == []


@pytest.mark.parametrize('damage', ['changed', 'processed', 'later'])
def test_recovery_refuses_changed_processed_or_non_head_batch(settings, damage):
    batch_id = failed(settings)
    with Store(settings.database) as store:
        if damage == 'changed':
            store.conn.execute("UPDATE raw_events SET text='changed' WHERE id=1")
        elif damage == 'processed':
            store.conn.execute("INSERT INTO raw_processing VALUES (1,'other','settled')")
        else:
            store.conn.execute("INSERT INTO pipeline_batches(id,scope,input_json,status) SELECT 'later',scope,input_json,'pending' FROM pipeline_batches WHERE id=?", (batch_id,))
            batch_id = 'later'
    before = rows(settings, 'pipeline_batches')
    with pytest.raises(Conflict):
        asyncio.run(recovery.recover_batch(settings.database, batch_id, 'skip', 'SKIP_PIPELINE_BATCH'))
    assert rows(settings, 'pipeline_batches') == before


@pytest.mark.parametrize('action', ['skip', 'rebatch'])
def test_daytime_router_failure_can_skip_or_start_smaller_event_batches(settings, monkeypatch, action):
    from test_route_scope_holds import api, Clock
    Clock.value = datetime(2026, 10, 10, 12, 0, tzinfo=p.TZ)
    seed(settings, count=6)
    def broken(request):
        raise OSError('Synthetic routing outage')
    api(settings, monkeypatch, broken)
    for _ in range(3):
        asyncio.run(p.flush_routes(settings.database))
        Clock.value += timedelta(minutes=11)
    with Store(settings.database, read_only=True) as store:
        batch_id = store.conn.execute("SELECT id FROM pipeline_batches WHERE status='waiting_materials'").fetchone()[0]
    assert batch_id.startswith('route:')
    assert recovery.recovery_preview(settings.database, batch_id, 5000)['originals'] == 12
    if action == 'skip':
        result = asyncio.run(recovery.recover_batch(settings.database, batch_id, action, 'SKIP_PIPELINE_BATCH'))
        assert result['skipped_originals'] == 12
        seed(settings, start=12, count=1, size=30)
        assert asyncio.run(p.advance(settings.database, include_recent=True, runner=short_runner))['processed_originals'] == 2
    else:
        result = asyncio.run(recovery.recover_batch(settings.database, batch_id, action, 'REBATCH_PIPELINE_BATCH', 5000))
        assert result['batches'] == 6 and all(key.startswith('pipeline:') for key in result['batch_ids'])
        assert asyncio.run(p.advance(settings.database, include_recent=True, runner=short_runner))['processed_originals'] == 2
