"""Synthetic fixtures for retained work, explicit adoption and atomic closure."""
import asyncio
import json
import sqlite3
from copy import deepcopy

import pytest

from test_public_features import settings,ingest,output_for,synthetic_runner
from serein.core.store import Store
from serein.deployment import save_settings
from serein.extensions import pipeline as p
from serein.extensions import pipeline_pending as pending


async def insufficient(role,request):
    return {'evidence_sufficient':False,'self_review':{}} if role=='event_writer' else output_for(role,request)


def isolation_inputs(settings):
    ingest(settings,1);ingest(settings,2)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-01T00:02:00Z' WHERE id=3")
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-01T00:03:00Z' WHERE id=4")


def isolation_output(role,request):
    output=output_for(role,request)
    if role=='track_router':
        template=output['track_updates'][0]
        output['track_updates']=[{**template,'track_ref':'new:'+str(i),'subject':'Synthetic '+str(i)} for i in (1,2)]
        for row in output['message_assignments']:
            row['primary_track_ref']='new:1' if row['source_message_id']<=2 else 'new:2'
    return output


@pytest.mark.parametrize('after_commit,error_type', [
    (False,sqlite3.OperationalError),(True,sqlite3.OperationalError),
    (False,asyncio.CancelledError),(True,asyncio.CancelledError),
])
def test_isolated_transaction_interruption_replays_without_duplicate_writes(settings,monkeypatch,after_commit,error_type):
    isolation_inputs(settings)
    calls=[]
    async def run(role,request):
        calls.append((role,tuple(m['id'] for m in request.get('component',{}).get('messages',[]))))
        return isolation_output(role,request)
    real_settle=p.settle
    interrupted=False
    def interrupt(*args,**kwargs):
        nonlocal interrupted
        if interrupted:return real_settle(*args,**kwargs)
        interrupted=True
        if after_commit:real_settle(*args,**kwargs)
        raise error_type('Synthetic interruption')
    monkeypatch.setattr(p,'settle',interrupt)
    with pytest.raises(error_type):
        asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==int(after_commit)
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==2*int(after_commit)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    assert result['events']==2 and result['pending']==0
    assert len(calls)==5  # Router + exactly two Curators and two Writers.
    before=list(calls)
    asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    assert calls==before
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==2
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==4
        assert store.conn.execute('SELECT count(*) FROM fact_event_settlement_operations').fetchone()[0]==2


@pytest.mark.parametrize('error_type',[ValueError,sqlite3.OperationalError,asyncio.CancelledError])
def test_isolation_does_not_swallow_config_storage_or_cancellation(settings,error_type):
    isolation_inputs(settings)
    calls=[]
    async def broken(role,request):
        calls.append(role)
        if role=='event_curator':raise error_type('Synthetic global error')
        return isolation_output(role,request)
    with pytest.raises(error_type):
        asyncio.run(p.advance(settings.database,include_recent=True,runner=broken))
    assert calls==['track_router','event_curator']
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==0
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0


@pytest.mark.parametrize('dependency',[
    'shared_sources','shared_tracks','mutable_base','bridge','foreign_context',
    'transitive_sources','recent_history','prior_tracks','round_gate','parked','images',
])
def test_uncertain_isolation_dependencies_use_original_batch_path(settings,monkeypatch,dependency):
    from serein.extensions import pipeline_groups as groups
    isolation_inputs(settings)
    captured={}
    real_freeze=groups.freeze
    def capture(database,batch,data):
        captured.update(batch=deepcopy(batch),data=deepcopy(data))
        raise asyncio.CancelledError()
    monkeypatch.setattr(groups,'freeze',capture)
    async def run(role,request):return isolation_output(role,request)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    data=captured['data'];a,b=data['components']
    if dependency=='shared_sources':b['messages'].append(a['messages'][0])
    elif dependency=='shared_tracks':b['track_ids']=a['track_ids']
    elif dependency=='mutable_base':a['base_event_candidates']=[{'event_id':'synthetic-mutable'}]
    elif dependency=='bridge':a['context_edges']=[{'relation':'bridge'}]
    elif dependency=='foreign_context':a['context_messages'].append(b['messages'][0])
    elif dependency=='transitive_sources':
        c=deepcopy(b);c['track_ids']=['synthetic-third'];c['messages']=[a['messages'][0],b['messages'][0]]
        data['components'].append(c)
    elif dependency=='recent_history':data['recent']=[a['messages'][0]]
    elif dependency=='prior_tracks':data['tracks']=[{'track_id':'synthetic-old'}]
    elif dependency=='round_gate':data['input_policy']['round_gate_enabled']=True
    elif dependency=='parked':data['parked']=[a['messages'][0]]
    elif dependency=='images':a['context_messages'][0]['metadata']['attachments']=[{'mime_type':'image/png'}]
    assert not real_freeze(settings.database,captured['batch'],data)
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]==1


@pytest.mark.parametrize('failed_role', ['event_curator', 'event_writer'])
@pytest.mark.parametrize('failed_group', [0, 1])
def test_independent_failure_settles_sibling_and_explicit_resume(settings, failed_role, failed_group):
    """Only a failed independent frozen group stays reserved, with its budget."""
    ingest(settings, 1)
    ingest(settings, 2)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-01T00:02:00Z' WHERE id=3")
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-01T00:03:00Z' WHERE id=4")
    calls = []
    def routed(request):
        rows = request['messages']
        return {'message_assignments': [
            {'source_message_id': row['id'], 'primary_track_ref': 'new:1' if row['id'] <= 2 else 'new:2',
             'context_track_refs': [], 'routing_role': 'primary_activity'} for row in rows],
            'track_updates': [
                {'track_ref': 'new:' + str(i), 'subject': 'Synthetic project ' + str(i),
                 'throughline': 'Independent synthetic project ' + str(i),
                 'event_policy': 'rolling_engineering', 'status': 'active'} for i in (1, 2)]}
    async def run(role, request, *, fail=True):
        if role == 'track_router':
            calls.append((role, -1))
            return routed(request)
        group = 0 if min(m['id'] for m in request['component']['messages']) <= 2 else 1
        calls.append((role, group))
        output = output_for(role, request)
        if fail and role == failed_role and group == failed_group:
            output.pop('events' if role == 'event_curator' else 'title')
        return output
    for _ in range(2):
        early = asyncio.run(p.advance(settings.database, include_recent=True, runner=run))
        assert early['status'] == 'pending' and early['events'] == 1, early
    result = asyncio.run(p.advance(settings.database, include_recent=True, runner=run))
    assert result['status'] == 'retained'
    assert calls.count((failed_role, failed_group)) == 3
    before = list(calls)
    asyncio.run(p.advance(settings.database, include_recent=True, runner=run))
    assert calls == before  # The exhausted budget survives another execution.
    with Store(settings.database, read_only=True) as store:
        batch = store.conn.execute('SELECT * FROM pipeline_batches WHERE id=?', (result['batch_id'],)).fetchone()
        components = json.loads(batch['input_json'])['components']
        assert len(components) == 2
        assert not ({m['id'] for m in components[0]['messages']} & {m['id'] for m in components[1]['messages']})
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0] == 1
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0] == 2
        retained = pending.entries(store.conn)[0]
        assert set(json.loads(store.conn.execute('SELECT source_ids_json FROM pipeline_pending_materials').fetchone()[0])) == ({1, 2} if failed_group == 0 else {3, 4})
        healthy = next(entry['batch_id'] for entry in json.loads(batch['input_json'])['isolated_groups']
                       if entry['source_ids'] == ([3, 4] if failed_group == 0 else [1, 2]))
        accepted = {row['role'] for row in store.conn.execute(
            'SELECT role FROM pipeline_jobs WHERE batch_id=? AND output_json IS NOT NULL', (healthy,))}
        assert {'event_curator:0', 'event_writer:0:0'} <= accepted
    from fastapi.testclient import TestClient
    from serein.api.http import create_app
    client=TestClient(create_app(settings,token='synthetic',live=True),headers={'Authorization':'Bearer synthetic'})
    detail=client.get('/v1/pipeline/pending/'+str(retained['id']))
    assert detail.status_code==200 and detail.json()['jobs']
    assert client.post('/v1/pipeline/resume-pending',json={'pending_id':retained['id'],'replan':'invalid'}).status_code==400
    assert client.post('/v1/pipeline/resume-pending',json={'pending_id':retained['id']}).json()['status']=='resumed'
    async def repaired(role, request):
        return await run(role, request, fail=False)
    completed = asyncio.run(p.advance(settings.database, include_recent=True, runner=repaired))
    assert completed['events'] == 2 and completed['pending'] == 0
    assert calls.count(('event_curator', 1-failed_group)) == calls.count(('event_writer', 1-failed_group)) == 1
    with Store(settings.database, read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0] == 2
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0] == 4
    after = list(calls)
    asyncio.run(p.advance(settings.database, include_recent=True, runner=repaired))
    assert calls == after


def test_isolated_failure_still_holds_later_material_in_the_same_chat(settings):
    isolation_inputs(settings)
    calls=[]
    async def run(role,request):
        calls.append(role)
        out=isolation_output(role,request)
        if role=='event_curator' and min(m['id'] for m in request['component']['messages'])==1:
            out.pop('events')
        return out
    for _ in range(3):asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    ingest(settings,3)
    before=list(calls)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=run))['status']=='blocked'
    assert before==calls
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]==3
        assert not store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id IN (5,6)').fetchone()


def test_isolated_event_and_source_receipt_rollback_together(settings,monkeypatch):
    isolation_inputs(settings)
    real=pending.finish_adoptions
    broken=True
    def fail(conn,*args):
        nonlocal broken
        real(conn,*args)
        if broken:
            broken=False
            raise sqlite3.OperationalError('Synthetic failure inside the transaction')
    monkeypatch.setattr(pending,'finish_adoptions',fail)
    calls=[]
    async def run(role,request):
        calls.append(role)
        return isolation_output(role,request)
    with pytest.raises(sqlite3.OperationalError):asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==0
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0
        assert store.conn.execute('SELECT count(*) FROM fact_event_settlement_operations').fetchone()[0]==0
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=run))['events']==2
    assert calls.count('event_curator')==calls.count('event_writer')==2


@pytest.mark.parametrize('change',['child_ownership','child_original','manifest_cover'])
def test_isolation_manifest_tampering_stops_before_model_or_settlement(settings,monkeypatch,change):
    from serein.extensions import pipeline_groups as groups
    isolation_inputs(settings)
    real=groups.freeze
    def freeze(*args):
        assert real(*args)
        raise asyncio.CancelledError()
    monkeypatch.setattr(groups,'freeze',freeze)
    calls=[]
    async def run(role,request):
        calls.append(role)
        return isolation_output(role,request)
    with pytest.raises(asyncio.CancelledError):asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    with Store(settings.database) as store:
        parent=store.conn.execute("SELECT id,input_json FROM pipeline_batches WHERE json_extract(input_json,'$.isolated_groups') IS NOT NULL").fetchone()
        data=json.loads(parent['input_json'])
        if change=='manifest_cover':
            data['isolated_groups'].pop()
            store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?',(json.dumps(data),parent['id']))
        else:
            key=data['isolated_groups'][0]['batch_id']
            child=json.loads(store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?',(key,)).fetchone()[0])
            if change=='child_ownership':child['messages'][0]['id']=999
            else:child['components'][0]['context_messages'][0]['content']='Synthetic changed frozen original'
            store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?',(json.dumps(child),key))
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=run))['status']=='needs_repair'
    assert calls==['track_router']
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==0


async def deferred_one_round(role,request):
    assert role!='event_writer'
    output=output_for(role,request)
    if role=='event_curator':
        output['decision_review']['events'][0]['admission']={'closed_by':None}
    return output


def deferred_cut(settings, expected_ids=(1,2)):
    ingest(settings)
    save_settings(settings.database,{'pipeline':{'round_gate_enabled':True}})
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=deferred_one_round))
    assert result['pending']==2 and result['events']==0
    assert result['settlement']['writer_stage']=='not_started'
    reason,=result['settlement']['reasons']
    assert reason['source_ids']==list(expected_ids) and '目前有 1 轮完整交流' in reason['reason']
    return result


def test_unchanged_deferred_cut_does_not_create_another_batch(settings):
    result=deferred_cut(settings)
    with Store(settings.database) as store:
        item=pending.entries(store.conn)[0]
        assert item['settlement']==result['settlement']
        assert '当前 1 轮完整交流，需要 2 轮' in item['reason']
        before=store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]
    with pytest.raises(ValueError,match='重新切分'):
        pending.resume(settings.database,item['id'])
    with Store(settings.database) as store:
        assert pending.entries(store.conn)[0]['resume_requires_replan']
        assert store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]==before
    assert pending.resume(settings.database,item['id'],replan=True)['status']=='resumed'


@pytest.mark.parametrize(('content','finish','diagnosis'),[
    ('{\n  "events":','length','第 2 行、第 12 列无法解析，上游报告输出长度已达上限'),
    ('{bad','stop','第 1 行、第 2 列无法解析。'),
    ([{'type':'text','text':'bad'}],'stop','message.content 不是文本'),
])
def test_unreadable_response_records_reason_and_preserves_retry_budget(settings,monkeypatch,content,finish,diagnosis):
    ingest(settings)
    save_settings(settings.database,{
        'models':[{'id':'synthetic','model':'synthetic','api_key':'test','base_url':'https://synthetic.invalid/v1'}],
        'assignments':{role:'synthetic' for role in p.ROLES},'pipeline':{'execution_mode':'api'}})
    async def reply(*args,**kwargs):
        return {'choices':[{'message':{'content':content},'finish_reason':finish}]}
    monkeypatch.setattr('serein.model_runtime.complete',reply)
    result=asyncio.run(p.advance(settings.database,include_recent=True))
    assert result['status']=='retained' and result['failures']==3
    with Store(settings.database,read_only=True) as store:
        rows=store.conn.execute('SELECT output_text,error FROM pipeline_attempts').fetchall()
        assert len(rows)==3 and all(diagnosis in row['error'] for row in rows)
        assert all((row['output_text']==content if isinstance(content,str) else json.loads(row['output_text'])==content) for row in rows)
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==0


def test_curator_unknown_field_is_retained_without_writing(settings):
    ingest(settings)
    calls=[]
    async def extra_field(role,request):
        calls.append(role)
        output=output_for(role,request)
        if role=='event_curator':output['events'][0]['primary_activity_details']='Synthetic extra summary'
        return output
    for _ in range(2):
        with pytest.raises(ValueError,match="unexpected=\\['primary_activity_details'\\]"):
            asyncio.run(p.advance(settings.database,include_recent=True,runner=extra_field))
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=extra_field))['status']=='retained'
    before=list(calls)
    asyncio.run(p.advance(settings.database,include_recent=True,runner=extra_field))
    assert calls==before and 'event_writer' not in calls
    with Store(settings.database) as store:
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==0
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0
        item=pending.entries(store.conn)[0]
    assert 'Synthetic extra summary' in pending.detail(settings.database,item['id'])['last_error']['output_text']


def retained(settings):
    ingest(settings)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=insufficient))
    assert result['events']==0 and result['pending']==2
    with Store(settings.database) as store:return pending.entries(store.conn)[0]


@pytest.mark.parametrize(('change','reason'),[
    ("UPDATE raw_events SET text='revised original' WHERE id=2",'已变化'),
    ("INSERT INTO raw_processing VALUES (2,'other-batch','settled')",'已结算'),
    ("UPDATE pipeline_pending_materials SET source_ids_json='[1,2,999]'",'已变化'),
])
def test_resume_requires_all_frozen_originals_before_copying_jobs(settings,change,reason):
    item=retained(settings)
    with Store(settings.database) as store:store.conn.execute(change)
    with pytest.raises(ValueError,match=reason):
        pending.resume(settings.database,item['id'])
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM pipeline_batches').fetchone()[0]==1
        assert store.conn.execute('SELECT status FROM pipeline_pending_materials').fetchone()[0]=='open'


def test_curator_reason_only_labels_remaining_sources():
    component={'memberships':[{'unit_root_message_id':10,'source_message_ids':[10,11]}]}
    plan={'hard_skips':[],'decision_review':{'dispositions':[{'disposition':'defer','unit_roots':[10],
          'parked_source_message_ids':[12],'reason':'等对方确认改约时间。'}]}}
    reason,=pending.settlement_reasons([(component,plan,[])],{11})
    assert reason['source_ids']==[11]
    assert '#12' in reason['reason'] and '等对方确认改约时间' in reason['reason']


def test_old_pending_reason_reports_saved_writer_stage_without_guessing(settings):
    item=retained(settings)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE pipeline_batches SET result_json=json_remove(result_json,'$.settlement') WHERE id=?",(item['batch_id'],))
        store.conn.execute('UPDATE pipeline_pending_materials SET reason=? WHERE id=?',
                           ('材料暂缓或 Writer 证据不足；保留切分方案等待补写',item['id']))
        assert pending.entries(store.conn)[0]['settlement']=={'writer_stage':'returned','reasons':[]}


def adopting(*,background=False,writer_fails=False,pending_plan=1):
    async def run(role,request):
        if role=='event_curator':
            component=request['component']
            if not request.get('context_read'):
                assert f'Book club plan {pending_plan}' not in request['prompt']
                return {'context_request':{'pending_material_id':component['pending_materials'][0]['pending_material_id'],'reason':'continue_pending'}}
            output=output_for(role,request)
            if not background:
                output['adopt_pending_material_ids']=[component['pending_material_read']['id']]
                output['events'][0]['owned_unit_roots']=[u['unit_root_message_id'] for u in component['memberships']]
            return output
        if role=='event_writer' and writer_fails:return {'evidence_sufficient':False,'self_review':{}}
        return output_for(role,request)
    return run


def same_target_pending(settings):
    ingest(settings)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))['events']==1
    ingest(settings,2)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=insufficient))['pending']==2
    ingest(settings,3)
    blocked=asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
    with Store(settings.database,read_only=True) as store:
        later,earlier=pending.entries(store.conn)
    assert blocked['status']=='retained' and str(earlier['id']) in blocked['reason']
    return earlier,later


@pytest.mark.parametrize('upgrade',[False,True])
def test_same_event_pending_resume_then_replan_on_current_leaf(settings,monkeypatch,upgrade):
    from fastapi.testclient import TestClient
    from serein import work_tasks
    from serein.api.http import create_app
    from test_event_append_capacity import _api_outputs

    earlier,later=same_target_pending(settings)
    calls=_api_outputs(settings,monkeypatch,lambda request:None)
    client=TestClient(create_app(settings,token='synthetic',live=True),
                      headers={'Authorization':'Bearer synthetic'})

    def resume(item,*,replan=False):
        result=client.post('/v1/pipeline/resume-pending',json={'pending_id':item['id'],'replan':replan})
        assert result.json()['status']=='resumed',result.text
        queued=client.post('/v1/pipeline/next',json={'include_recent':True}).json()
        return asyncio.run(work_tasks.execute(settings.database,'pipeline',
            lambda:work_tasks.work(settings,'pipeline',{'include_recent':True}),queued_id=queued['run_id']))

    # Continuing the later cut cannot overtake an earlier open reservation.
    assert resume(later)['events']==0
    if upgrade:
        with Store(settings.database) as store:
            store.conn.execute("""UPDATE pipeline_batches SET input_json=json_set(input_json,'$.runtime_revision','old')
                WHERE id IN (SELECT batch_id FROM pipeline_pending_materials)""")
        assert client.post('/v1/pipeline/resume-pending',json={'pending_id':earlier['id']}).is_client_error
    assert resume(earlier,replan=upgrade)['events']==1
    assert [r['role'] for r in calls]==(['event_curator','event_writer'] if upgrade else ['event_writer'])
    with Store(settings.database,read_only=True) as store:
        assert [r[0] for r in store.conn.execute('SELECT raw_id FROM raw_processing ORDER BY raw_id')]==[1,2,3,4]
        current=store.conn.execute("SELECT item_id,body FROM fact_events WHERE status='active'").fetchone()
    assert pending.detail(settings.database,earlier['id'])['status']=='resolved'
    assert pending.detail(settings.database,later['id'])['status']=='open'

    # The saved later draft still targets the old leaf. Never redirect it to the successor.
    calls.clear()
    if not upgrade:
        assert resume(later)['events']==0
        assert not calls and pending.detail(settings.database,later['id'])['status']=='open'
    assert resume(later,replan=True)['events']==1
    assert calls[-1]['event']['base_event_ids']==[current['item_id']]
    with Store(settings.database,read_only=True) as store:
        active,=store.conn.execute("SELECT item_id,body FROM fact_events WHERE status='active'")
        assert active['body']==current['body']+'\n\nWe agreed to Book club plan 3'
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==3
        assert store.conn.execute('SELECT count(*) FROM fact_event_sources WHERE item_id=?',(active['item_id'],)).fetchone()[0]==6
        assert [r[0] for r in store.conn.execute('SELECT outcome FROM raw_processing')]==['settled']*6
        assert all(item['status']=='resolved' for item in pending.entries(store.conn))


def test_new_work_cannot_overtake_pending_on_replaced_event(settings):
    earlier,later=same_target_pending(settings)
    pending.resume(settings.database,earlier['id'])
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))['events']==1
    ingest(settings,4)
    blocked=asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
    assert blocked['status']=='retained' and str(later['id']) in blocked['reason']
    with Store(settings.database,read_only=True) as store:
        assert not store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id>=5').fetchone()
    pending.resume(settings.database,later['id'],replan=True)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))['events']==1
    with Store(settings.database,read_only=True) as store:
        assert [r[0] for r in store.conn.execute('SELECT raw_id FROM raw_processing ORDER BY raw_id')]==[1,2,3,4,5,6]


@pytest.mark.parametrize('other',['running','replanning','overlapping'])
def test_same_target_does_not_bypass_active_or_ambiguous_reservation(settings,other):
    earlier,later=same_target_pending(settings)
    pending.resume(settings.database,earlier['id'])
    if other!='overlapping':
        pending.resume(settings.database,later['id'],replan=other=='replanning')
    else:
        with Store(settings.database) as store:
            store.conn.execute("UPDATE pipeline_pending_materials SET source_ids_json='[4,5,6]' WHERE id=?",(later['id'],))
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
    assert result['status']=='retained' and str(later['id']) in result['reason']
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==1
        assert not store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id>2').fetchone()
    if other=='running':
        # Both complete drafts are now parked against one another. Neither
        # needs another model request to let the older one finish.
        async def no_request(*args):
            pytest.fail('a saved draft should be reused')
        assert asyncio.run(p.advance(settings.database,include_recent=True,runner=no_request))['status']=='retained'
        with Store(settings.database,read_only=True) as store:
            assert [(m['status'],m['batch_status']) for m in pending.entries(store.conn)]==[('open','waiting_materials')]*2
        pending.resume(settings.database,earlier['id'])
        assert asyncio.run(p.advance(settings.database,include_recent=True,runner=no_request))['events']==1
        assert pending.detail(settings.database,later['id'])['status']=='open'


@pytest.mark.parametrize('switch_target',[False,True])
def test_distinct_targets_on_one_track_do_not_give_priority_on_switch(settings,switch_target):
    def advance(target=None,*,hold=False):
        async def choose(role,request):
            if role=='event_writer' and hold:return await insufficient(role,request)
            output=output_for(role,request)
            if role=='event_curator':
                bases=request['component']['base_event_candidates']
                selected=[b['event_id'] for b in bases if target in b['source_message_ids']]
                output['events'][0].update(action='extend' if selected else 'create',base_event_ids=selected)
            return output
        return asyncio.run(p.advance(settings.database,include_recent=True,runner=choose))

    for number in (1,2):
        ingest(settings,number)
        assert advance()['events']==1
    ingest(settings,3)
    assert advance(1,hold=True)['pending']==2
    ingest(settings,4)
    result=advance(3,hold=switch_target)
    if switch_target:
        with Store(settings.database,read_only=True) as store:
            later,earlier=pending.entries(store.conn)
        pending.resume(settings.database,earlier['id'],replan=True)
        blocked=advance(3)
        assert blocked['status']=='retained' and str(later['id']) in blocked['reason']
    else:
        assert result['events']==1
    with Store(settings.database,read_only=True) as store:
        assert not store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id IN (5,6)').fetchone()


def test_settled_update_in_mixed_batch_does_not_reserve_its_successor(settings):
    ingest(settings)
    asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
    ingest(settings,2);ingest(settings,3)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-02T00:02:00Z' WHERE id IN (5,6)")
        track=store.conn.execute('SELECT id FROM pipeline_tracks').fetchone()[0]

    async def separate(role,request):
        output=output_for(role,request)
        if role=='track_router':
            for row in output['message_assignments']:
                row['primary_track_ref']='new:1' if row['source_message_id'] in (5,6) else track
            card=output['track_updates'][0]
            card['track_ref']=track
            if len(request['messages'])>2:
                output['track_updates'].append({**card,'track_ref':'new:1','subject':'Independent plan'})
        if role=='event_writer' and not request['event']['base_event_ids']:return await insufficient(role,request)
        return output

    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=separate))['events']==1
    ingest(settings,4)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=separate))['events']==1
    with Store(settings.database,read_only=True) as store:
        item,=pending.entries(store.conn)
        assert item['status']=='open' and item['source_ids']==[5,6]


def test_same_target_explicit_whole_adoption_still_settles_together(settings):
    ingest(settings)
    asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
    ingest(settings,2)
    asyncio.run(p.advance(settings.database,include_recent=True,runner=insufficient))
    ingest(settings,3)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=adopting(pending_plan=2)))
    assert result['events']==1 and result['processed_originals']==4
    with Store(settings.database,read_only=True) as store:
        item,=pending.entries(store.conn)
        assert item['status']=='resolved'
        active=store.conn.execute("SELECT item_id FROM fact_events WHERE status='active'").fetchone()[0]
        assert store.conn.execute('SELECT count(*) FROM fact_event_sources WHERE item_id=?',(active,)).fetchone()[0]==6


def test_insufficient_is_reserved_and_resume_reuses_the_cut(settings):
    item=retained(settings)
    assert item['kind']=='writing'
    explanation=item['settlement']
    assert explanation['writer_stage']=='returned'
    assert explanation['reasons'][0]['source_ids']==[1,2]
    assert 'Writer 已审阅' in explanation['reasons'][0]['reason']
    assert pending.detail(settings.database,item['id'])['settlement']==explanation
    async def forbidden(*args):pytest.fail('Unchanged retained work was called automatically')
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=forbidden))['status']=='current'
    p.initialize(settings.database)
    with Store(settings.database) as store:
        data=json.loads(store.conn.execute('SELECT input_json FROM pipeline_batches').fetchone()[0])
        assert 'components' in data
        assert not json.loads(store.conn.execute("SELECT request_json FROM pipeline_jobs WHERE role LIKE 'event_writer:%'").fetchone()[0]).get('task_snapshot_compacted')
    pending.resume(settings.database,item['id'])
    calls=[]
    async def good(role,request):calls.append(role);return output_for(role,request)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=good))['events']==1
    assert calls==['event_writer']
    with Store(settings.database) as store:assert pending.entries(store.conn)[0]['status']=='resolved'


def test_prompt_limit_retains_once_without_model_calls(settings):
    ingest(settings);save_settings(settings.database,{'pipeline':{'max_prompt_chars':1}})
    async def forbidden(*args):pytest.fail('Oversized prompt reached model')
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=forbidden))
    assert result['status']=='retained'
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=forbidden))['status']=='current'
    with Store(settings.database) as store:
        item=pending.entries(store.conn)[0]
        assert item['last_attempt']['output_chars']==0 and item['kind']=='unrouted'
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0


def test_resume_keeps_old_cut_even_after_an_independent_new_event(settings):
    item=retained(settings);ingest(settings,2)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))['events']==1
    pending.resume(settings.database,item['id']);calls=[]
    async def good(role,request):calls.append(role);return output_for(role,request)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=good))['events']==1
    assert calls==['event_writer']


def test_retained_originals_are_short_references_in_router_prompt(settings):
    item=retained(settings);ingest(settings,2)
    calls=[]
    async def good(role,request):
        if role=='track_router':
            calls.append(role)
            assert 'Book club plan 1' not in request['prompt']
            assert 'Agreed to plan 1' not in request['prompt']
            assert 'pending_material_id' in request['prompt']
        return output_for(role,request)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=good))['events']==1
    assert calls==['track_router']


def test_track_context_supplement_excludes_reserved_originals(settings):
    item=retained(settings);ingest(settings,2)
    p.initialize(settings.database);batch=p.new_batch(settings.database,True)
    data=json.loads(batch['input_json'])
    routed=asyncio.run(p.route_batch(settings.database,batch,data,synthetic_runner))
    data=p.save_routing_snapshot(settings.database,batch,data,routed)
    component=data['components'][0]
    assert item['source_ids']==[1,2]
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM pipeline_routes WHERE raw_id IN (1,2)').fetchone()[0]==2
        old_tracks=[json.loads(row[0])['primary_track_id'] for row in store.conn.execute(
            'SELECT route_json FROM pipeline_routes WHERE raw_id IN (1,2) ORDER BY raw_id')]
    assert component['track_ids'][0] in old_tracks
    assert component['track_ids'][0] in [card['track_id'] for card in routed['tracks']]
    supplement=p.extend_track_context(settings.database,component,{
        'track_id':component['track_ids'][0],
        'before_message_id':min(m['id'] for m in component['messages'])},curator=True)
    assert not set(item['source_ids']).intersection(supplement['context_receipt']['read_source_ids'])
    writer=p.extend_track_context(settings.database,component,{
        'track_id':component['track_ids'][0],
        'before_message_id':min(m['id'] for m in component['messages'])},curator=False)
    assert not set(item['source_ids']).intersection(writer['context_receipt']['read_source_ids'])


def test_curator_track_supplement_keeps_reserved_dialogue_unit_whole(settings):
    item=retained(settings);ingest(settings,2)
    p.initialize(settings.database);batch=p.new_batch(settings.database,True)
    data=json.loads(batch['input_json'])
    routed=asyncio.run(p.route_batch(settings.database,batch,data,synthetic_runner))
    component=p.save_routing_snapshot(settings.database,batch,data,routed)['components'][0]
    query={'track_id':component['track_ids'][0],
           'before_message_id':min(m['id'] for m in component['messages'])}
    with Store(settings.database) as store:
        store.conn.execute('UPDATE pipeline_pending_materials SET source_ids_json=? WHERE id=?',
                           (json.dumps([2]),item['id']))
    blocked=p.extend_track_context(settings.database,component,query,curator=True)
    assert not {1,2}.intersection(blocked['context_receipt']['read_source_ids'])
    assert 1 in blocked['context_receipt']['omitted_unit_roots']
    writer=p.extend_track_context(settings.database,component,query,curator=False)
    assert 2 not in writer['context_receipt']['read_source_ids']
    with Store(settings.database) as store:
        store.conn.execute("UPDATE pipeline_pending_materials SET status='resolved' WHERE id=?",(item['id'],))
    released=p.extend_track_context(settings.database,component,query,curator=True)
    assert {1,2}.issubset(released['context_receipt']['read_source_ids'])


def test_partial_batch_resume_never_rewrites_the_successful_event(settings):
    ingest(settings);ingest(settings,2)
    async def run(role,request):
        out=output_for(role,request)
        if role=='track_router':
            for index,row in enumerate(out['message_assignments']):row['primary_track_ref']='new:1' if index<2 else 'new:2'
            out['track_updates'].append({**out['track_updates'][0],'track_ref':'new:2','subject':'Independent synthetic plan'})
        if role=='event_writer' and min(m['id'] for m in request['messages'])==1:return {'evidence_sufficient':False,'self_review':{}}
        return out
    # Keep the two pairs within a single transport window.
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-01T00:02:00Z' WHERE id=3")
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-01T00:03:00Z' WHERE id=4")
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=run))['events']==1
    with Store(settings.database) as store:
        item=pending.entries(store.conn)[0]
        assert item['source_ids']==[1,2]
        assert 'Writer 判断涉及 2 条原话的事件证据不足' in item['reason']
        assert '同批已保存 1 条事件' in item['reason']
        assert [row['source_ids'] for row in item['settlement']['reasons']]==[[1,2]]
        existing=dict(store.conn.execute('SELECT item_id,body FROM fact_events').fetchone())
    pending.resume(settings.database,item['id']);calls=[]
    async def good(role,request):calls.append(role);return output_for(role,request)
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=good))['events']==1
    assert calls==['event_writer']
    with Store(settings.database) as store:
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==2
        assert store.conn.execute('SELECT body FROM fact_events WHERE item_id=?',(existing['item_id'],)).fetchone()[0]==existing['body']


@pytest.mark.parametrize('background',[False,True])
def test_future_event_closes_only_explicit_whole_adoption(settings,background):
    item=retained(settings);ingest(settings,2)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=adopting(background=background)))
    assert result['events']==1 and result['pending']==0
    with Store(settings.database) as store:
        saved=next(i for i in pending.entries(store.conn) if i['id']==item['id'])
        assert saved['status']==('open' if background else 'resolved')
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==(2 if background else 4)
        if not background:assert saved['resolved_event_ids']


def test_failed_adopting_writer_leaves_old_pending_open(settings):
    item=retained(settings);ingest(settings,2)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=adopting(writer_fails=True)))
    assert result['events']==0
    with Store(settings.database) as store:
        assert next(i for i in pending.entries(store.conn) if i['id']==item['id'])['status']=='open'
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0
        latest=pending.entries(store.conn)[0]['id']
    pending.resume(settings.database,latest)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))
    assert result['events']==1
    with Store(settings.database) as store:
        assert all(i['status']=='resolved' for i in pending.entries(store.conn))


def test_partial_or_fabricated_adoption_is_rejected(settings):
    item=retained(settings);ingest(settings,2)
    p.initialize(settings.database);batch=p.new_batch(settings.database,True)
    data=json.loads(batch['input_json']);routed=asyncio.run(p.route_batch(settings.database,batch,data,synthetic_runner))
    data=p.save_routing_snapshot(settings.database,batch,data,routed)
    component=data['components'][0];component['pending_materials']=pending.catalog(settings.database,component)
    with pytest.raises(ValueError):pending.adopted_component(component,{'adopt_pending_material_ids':[item['id']]})
    component=pending.read_material(settings.database,component,item['id'])
    adopted=pending.adopted_component(component,{'adopt_pending_material_ids':[item['id']]})
    with pytest.raises(ValueError,match='整份承接'):
        pending.check_adoption(adopted,{'events':[{'source_message_ids':[1,3,4]}],'skip_source_message_ids':[],'defer_source_message_ids':[2]})


def test_final_save_failure_does_not_consume_pending(settings,monkeypatch):
    item=retained(settings);ingest(settings,2)
    from serein.compat.events import Events
    def fail(*args,**kwargs):raise RuntimeError('synthetic storage failure')
    monkeypatch.setattr(Events,'settle',fail)
    with pytest.raises(RuntimeError):asyncio.run(p.advance(settings.database,include_recent=True,runner=adopting()))
    with Store(settings.database) as store:
        assert next(i for i in pending.entries(store.conn) if i['id']==item['id'])['status']=='open'
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0


def test_transaction_rolls_back_adoption_and_event_together(settings,monkeypatch):
    item=retained(settings);ingest(settings,2)
    original=pending.finish_adoptions
    def fail(conn,*args):original(conn,*args);raise RuntimeError('synthetic before-commit failure')
    monkeypatch.setattr(pending,'finish_adoptions',fail)
    with pytest.raises(RuntimeError):asyncio.run(p.advance(settings.database,include_recent=True,runner=adopting()))
    with Store(settings.database) as store:
        assert next(i for i in pending.entries(store.conn) if i['id']==item['id'])['status']=='open'
        assert store.conn.execute('SELECT count(*) FROM fact_events').fetchone()[0]==0
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0


def test_latest_bad_output_is_accessible_without_becoming_an_event(settings):
    ingest(settings)
    async def malformed(role,request):
        return {'bad_output':'SYNTHETIC_UNACCEPTED'} if role=='event_curator' else output_for(role,request)
    for _ in range(2):
        with pytest.raises(ValueError):asyncio.run(p.advance(settings.database,include_recent=True,runner=malformed))
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=malformed))['status']=='retained'
    with Store(settings.database) as store:item=pending.entries(store.conn)[0]
    result=pending.detail(settings.database,item['id'])
    assert 'SYNTHETIC_UNACCEPTED' in result['last_attempt']['output_text']
    assert len(result['messages'])==2


def test_http_pending_auth_resume_and_busy_lease(settings):
    from fastapi.testclient import TestClient
    from serein.api.http import create_app
    item=retained(settings)
    client=TestClient(create_app(settings,token='synthetic',live=True))
    assert client.get('/v1/pipeline/pending/'+str(item['id'])).status_code==401
    client.headers['Authorization']='Bearer synthetic'
    assert client.get('/v1/pipeline/status').json()['pending_materials'][0]['id']==item['id']
    assert client.get('/v1/pipeline/pending/'+str(item['id'])).json()['jobs']
    assert client.post('/v1/pipeline/resume-pending',json={'pending_id':True}).status_code==400
    assert client.post('/v1/pipeline/resume-pending',json={'pending_id':item['id']}).json()['status']=='resumed'


def resolution_client(settings):
    from fastapi.testclient import TestClient
    from serein.api.http import create_app
    return TestClient(create_app(settings,token='synthetic',live=True),
                      headers={'Authorization':'Bearer synthetic'})


def stale_adoption(settings):
    item=retained(settings)
    ingest(settings,2)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=adopting()))
    assert result['events']==1 and result['processed_originals']==4
    with Store(settings.database) as store:
        closed=pending.entries(store.conn)[0]
        assert closed['status']=='resolved' and len(closed['resolved_event_ids'])==1
        # Simulate an old open row. Keep the actual later settlement and all receipts.
        store.conn.execute("UPDATE pipeline_pending_materials SET status='open',resolved_event_ids_json='[]'")
        store.conn.execute("UPDATE pipeline_batches SET input_json=json_set(input_json,'$.runtime_revision','old') WHERE id=?",
                           (item['batch_id'],))
    return closed


def resolution_snapshot(settings):
    with Store(settings.database,read_only=True) as store:
        return {t:[tuple(r) for r in store.conn.execute('SELECT * FROM '+t+' ORDER BY rowid')]
                for t in ('raw_events','raw_processing','fact_events','fact_event_sources',
                          'fact_event_settlement_operations','pipeline_event_details','pipeline_jobs',
                          'pipeline_attempts','pipeline_batches','pipeline_routes','background_state')}


def test_verified_pending_closure_is_explicit_and_does_not_rerun_a_stale_plan(settings):
    item=stale_adoption(settings)
    client=resolution_client(settings)
    for replan,reason in [(False,'版本已变化'),(True,'原话已结算')]:
        error=client.post('/v1/pipeline/resume-pending',json={'pending_id':item['id'],'replan':replan})
        assert error.status_code==400 and reason in error.json()['detail']
    assert client.post('/v1/pipeline/recovery-preview',json={'batch_id':item['batch_id']}).status_code==400
    before=resolution_snapshot(settings)
    detail=client.get(f"/v1/pipeline/pending/{item['id']}").json()
    proof=detail['resolution']
    assert (proof['settled'],proof['skipped'],proof['manual_skip'])==(2,0,0)
    assert proof['event_ids']==item['resolved_event_ids']
    target='/v1/pipeline/resolve-pending'
    body={'pending_id':item['id'],'revision':proof['revision']}
    assert client.post(target,json=body).status_code==400
    body['confirm']='RESOLVE_PROCESSED_PENDING'
    assert client.post(target,json=body,headers={'Authorization':''}).status_code==401
    assert client.post(target,json=dict(body,pending_id=True)).status_code==400
    assert client.post(target,json=dict(body,revision='stale')).status_code==400
    assert client.get('/v1/pipeline/status').json()['pending_materials'][0]['status']=='open'
    response=client.post(target,json=body)
    assert response.status_code==200 and response.json()['status']=='resolved'
    assert client.post(target,json=body).status_code==400
    assert resolution_snapshot(settings)==before
    after=client.get('/v1/pipeline/status').json()['pending_materials'][0]
    assert after['status']=='resolved' and after['resolved_event_ids']==item['resolved_event_ids']
    assert after['source_ids']==item['source_ids'] and after['reason']==item['reason']


@pytest.mark.parametrize('mode',['settled','skipped','manual_skip','mixed'])
def test_pending_resolution_uses_frozen_replan_or_manual_receipt(settings,mode):
    client=resolution_client(settings)
    if mode=='manual_skip':
        from test_pipeline_batch_recovery import failed
        original=failed(settings,tail=True)
        result=client.post('/v1/pipeline/skip-batch',json={'batch_id':original,'confirm':'SKIP_PIPELINE_BATCH'})
        assert result.json()['skipped_originals']==8
    else:
        if mode=='mixed':
            ingest(settings);ingest(settings,2)
            with Store(settings.database) as store:
                store.conn.execute("UPDATE raw_events SET created_at=replace(created_at,'01-02T00:0','01-01T00:1') WHERE id>=3")
            original=asyncio.run(p.advance(settings.database,include_recent=True,runner=insufficient))['batch_id']
        else:
            original=retained(settings)['batch_id']
        assert client.post('/v1/pipeline/resume-pending',json={'pending_id':1,'replan':True}).json()['status']=='resumed'
        async def run(role,request):
            if role!='event_curator' or mode=='settled':return output_for(role,request)
            out=output_for(role,request)
            roots=[3,4] if mode=='mixed' else [1,2]
            if mode=='mixed':out['events'][0]['owned_unit_roots']=[1,2]
            else:out['events']=[];out['decision_review']['events']=[]
            out['skip_unit_roots']=roots
            out['decision_review']['dispositions']=[{'disposition':'skip','unit_roots':roots,
                                                     'reason':'background only','parked_source_message_ids':[]}]
            return out
        result=asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
        assert result['processed_originals']==(4 if mode=='mixed' else 2)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE pipeline_pending_materials SET status='open',batch_id=?,resolved_event_ids_json='[]'",(original,))
    p.initialize(settings.database)  # done producers may have only the compact Router frame
    before=resolution_snapshot(settings)
    detail=client.get('/v1/pipeline/pending/1').json()
    proof=detail['resolution']
    expected={'settled':(2,0,0),'skipped':(0,2,0),'manual_skip':(0,0,8),'mixed':(2,2,0)}
    assert (proof['settled'],proof['skipped'],proof['manual_skip'])==expected[mode]
    assert bool(proof['event_ids'])==(mode in ('settled','mixed'))
    result=client.post('/v1/pipeline/resolve-pending',json={'pending_id':1,'revision':proof['revision'],
                                                          'confirm':'RESOLVE_PROCESSED_PENDING'})
    assert result.status_code==200 and resolution_snapshot(settings)==before
    closed=client.get('/v1/pipeline/status').json()['pending_materials'][0]
    assert closed['status']==('resolved_skipped' if mode=='manual_skip' else 'resolved')
    assert closed['resolved_event_ids']==proof['event_ids']
    if mode!='settled':
        # An outcome plus a count without the original authorization is insufficient.
        with Store(settings.database) as store:
            store.conn.execute("UPDATE pipeline_pending_materials SET status='open'")
            if mode=='manual_skip':
                assert not store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id=9').fetchone()
                store.conn.execute("UPDATE pipeline_batches SET result_json=json_remove(result_json,'$.source_message_ids') WHERE id=?",(original,))
            else:
                store.conn.execute("UPDATE pipeline_jobs SET output_json=NULL WHERE role LIKE 'event_curator:%'")
        assert 'resolution' not in client.get('/v1/pipeline/pending/1').json()


@pytest.mark.parametrize('change',[
    "DELETE FROM raw_processing WHERE raw_id=1",
    "DELETE FROM raw_events WHERE id=1",
    "UPDATE raw_events SET text='changed' WHERE id=1",
    "UPDATE raw_events SET metadata_json='{\"changed\":true}' WHERE id=1",
    "UPDATE raw_processing SET outcome='archived_only'",
    "UPDATE raw_processing SET outcome='auto_boundary'",
    "UPDATE raw_processing SET outcome='skipped'",
    "UPDATE raw_processing SET outcome='manual_skip'",
    "UPDATE raw_processing SET operation_id='other'",
    "UPDATE pipeline_pending_materials SET source_ids_json='[1,1,2]'",
    "UPDATE pipeline_pending_materials SET source_ids_json='[1]'",
    "UPDATE pipeline_pending_materials SET scope='other'",
    "UPDATE pipeline_batches SET input_json=json_set(input_json,'$.routing_messages[0].id',2)",
    "UPDATE pipeline_batches SET status='pending' WHERE id=(SELECT batch_id FROM pipeline_pending_materials)",
    "UPDATE pipeline_pending_materials SET status='running'",
    "UPDATE pipeline_jobs SET output_json='{}' WHERE role='event_curator:0:context'",
    "UPDATE pipeline_event_details SET details_json='{}'",
    "UPDATE fact_event_sources SET content='changed' WHERE message_id='u1'",
    "DELETE FROM fact_event_sources WHERE message_id='a1'",
    "UPDATE fact_event_settlement_operations SET result_json='{}'",
    "UPDATE fact_event_settlement_operations SET result_json='invalid'",
    """UPDATE fact_event_settlement_operations SET result_json=json_insert(result_json,'$.items[0].source_refs[#]',
        json_extract(result_json,'$.items[0].source_refs[0]'))""",
    "UPDATE fact_event_settlement_operations SET result_json=json_set(result_json,'$.items[0].origin_id','other')",
    """INSERT INTO pipeline_pending_materials(batch_id,scope,status,kind,source_ids_json,reason,updated_at)
       SELECT operation_id,scope,'running','writing','[1,2]','already reserved','now'
       FROM raw_processing,pipeline_pending_materials WHERE raw_id=1""",
])
def test_pending_resolution_refuses_changed_ambiguous_or_claimed_sources(settings,change):
    stale_adoption(settings)
    client=resolution_client(settings)
    path='/v1/pipeline/pending/1'
    proof=client.get(path).json()['resolution']
    with Store(settings.database) as store:store.conn.execute(change)
    before=resolution_snapshot(settings)
    assert 'resolution' not in client.get(path).json()
    response=client.post('/v1/pipeline/resolve-pending',json={'pending_id':1,'revision':proof['revision'],
                                                            'confirm':'RESOLVE_PROCESSED_PENDING'})
    assert response.status_code==400 and resolution_snapshot(settings)==before
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute("SELECT status FROM pipeline_pending_materials WHERE id=1").fetchone()[0] in ('open','running')


def test_pending_resolution_rechecks_revision_and_pipeline_lease(settings):
    from serein.work_tasks import enqueue
    stale_adoption(settings)
    client=resolution_client(settings)
    def confirm():
        return {'pending_id':1,'revision':client.get('/v1/pipeline/pending/1').json()['resolution']['revision'],
                'confirm':'RESOLVE_PROCESSED_PENDING'}
    old=confirm()
    with Store(settings.database) as store:
        store.conn.execute("UPDATE pipeline_pending_materials SET updated_at='changed'")
    assert client.post('/v1/pipeline/resolve-pending',json=old).status_code==400
    current=confirm()
    assert current!=old
    assert enqueue(settings.database,'pipeline')['status']=='queued'
    before=resolution_snapshot(settings)
    assert client.post('/v1/pipeline/resolve-pending',json=current).status_code==400
    assert resolution_snapshot(settings)==before and confirm()==current


def test_pending_resolution_preserves_another_curators_frozen_read(settings):
    stale_adoption(settings)
    client=resolution_client(settings)
    path='/v1/pipeline/pending/1'
    proof=client.get(path).json()['resolution']
    with Store(settings.database) as store:
        store.conn.execute("""INSERT INTO pipeline_batches(id,scope,input_json,status)
            SELECT 'other',scope,'{}','pending' FROM pipeline_pending_materials""")
        store.conn.execute("""INSERT INTO pipeline_jobs SELECT 'other:curator','other',role,request_json,output_json
            FROM pipeline_jobs WHERE json_extract(output_json,'$.context_request.pending_material_id')=1""")
    assert 'resolution' not in client.get(path).json()
    assert client.post('/v1/pipeline/resolve-pending',json={'pending_id':1,'revision':proof['revision'],
        'confirm':'RESOLVE_PROCESSED_PENDING'}).status_code==400


def test_pending_resolution_only_one_concurrent_confirmation_succeeds(settings):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    stale_adoption(settings)
    clients=[resolution_client(settings) for _ in range(2)]
    proof=clients[0].get('/v1/pipeline/pending/1').json()['resolution']
    barrier=Barrier(2)
    def confirm(client):
        barrier.wait(timeout=10)
        return client.post('/v1/pipeline/resolve-pending',json={'pending_id':1,'revision':proof['revision'],
                                                            'confirm':'RESOLVE_PROCESSED_PENDING'}).status_code
    before=resolution_snapshot(settings)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm,clients))==[200,400]
    assert resolution_snapshot(settings)==before


def test_lowering_input_target_cannot_retire_an_explicitly_resumed_frame(settings):
    ingest(settings);ingest(settings,2)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET text=text||?,created_at='2025-01-01T00:02:00Z'",('x'*800,))
    async def fail(role,request):
        if role=='event_writer':raise ValueError('synthetic writer failure')
        return output_for(role,request)
    for _ in range(2):
        with pytest.raises(ValueError):asyncio.run(p.advance(settings.database,include_recent=True,runner=fail))
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=fail))['status']=='retained'
    with Store(settings.database) as store:item=pending.entries(store.conn)[0]
    save_settings(settings.database,{'pipeline':{'max_input_chars':2000}})
    pending.resume(settings.database,item['id']);calls=[]
    async def good(role,request):calls.append(role);return output_for(role,request)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=good))
    assert result['batch_id']==item['batch_id'] and result['processed_originals']==4
    assert calls==['event_writer']


def test_replanned_pending_keeps_previous_failed_output_visible(settings):
    ingest(settings)
    async def malformed(role,request):
        return {'bad_output':'SYNTHETIC_UNACCEPTED'} if role=='event_curator' else output_for(role,request)
    for _ in range(2):
        with pytest.raises(ValueError):asyncio.run(p.advance(settings.database,include_recent=True,runner=malformed))
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=malformed))['status']=='retained'
    with Store(settings.database) as store:item=pending.entries(store.conn)[0]
    resumed=pending.resume(settings.database,item['id'],replan=True)
    assert resumed['batch_id']!=item['batch_id']
    assert 'SYNTHETIC_UNACCEPTED' in pending.detail(settings.database,item['id'])['last_attempt']['output_text']
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))['events']==1
    p.initialize(settings.database)
    assert 'SYNTHETIC_UNACCEPTED' in pending.detail(settings.database,item['id'])['last_error']['output_text']


def test_prompt_limit_parks_even_after_an_earlier_model_failure(settings):
    ingest(settings)
    async def failed(role,request):
        if role=='event_writer':raise ValueError('synthetic failed writer')
        return output_for(role,request)
    with pytest.raises(ValueError):asyncio.run(p.advance(settings.database,include_recent=True,runner=failed))
    save_settings(settings.database,{'pipeline':{'max_prompt_chars':1}})
    async def forbidden(*args):pytest.fail('Prompt over limit reached model')
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=forbidden))['status']=='retained'
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=forbidden))['status']=='current'


def test_mixed_batch_is_not_labeled_fully_cut_when_one_component_failed_curator(settings):
    ingest(settings);ingest(settings,2)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-01T00:02:00Z' WHERE id=3")
        store.conn.execute("UPDATE raw_events SET created_at='2025-01-01T00:03:00Z' WHERE id=4")
    async def run(role,request):
        out=output_for(role,request)
        if role=='track_router':
            for index,row in enumerate(out['message_assignments']):row['primary_track_ref']='new:1' if index<2 else 'new:2'
            out['track_updates'].append({**out['track_updates'][0],'track_ref':'new:2','subject':'Independent synthetic plan'})
        if role=='event_curator' and min(m['id'] for m in request['component']['messages'])==3:
            raise ValueError('synthetic invalid cut')
        return out
    for _ in range(2):
        with pytest.raises(ValueError):asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=run))['status']=='retained'
    with Store(settings.database) as store:assert pending.entries(store.conn)[0]['kind']=='routing'


def large_retained(settings):
    ingest(settings)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE raw_events SET text=text||? WHERE id=2",('PENDING_LARGE_'+'x'*45000,))
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=insufficient))['pending']==2
    with Store(settings.database) as store:return pending.entries(store.conn)[0]


def test_pending_read_over_30k_uses_prompt_room_not_the_batch_input_target(settings):
    item=large_retained(settings)
    save_settings(settings.database,{'pipeline':{'max_input_chars':2000}})
    ingest(settings,2)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=adopting()))
    assert result['events']==1 and result['processed_originals']==4
    with Store(settings.database) as store:assert pending.entries(store.conn)[0]['status']=='resolved'


def test_oversized_optional_pending_is_omitted_without_blocking_new_material(settings):
    item=large_retained(settings);ingest(settings,2)
    save_settings(settings.database,{'pipeline':{'max_prompt_chars':40000}})
    called=[]
    async def run(role,request):
        if role=='event_curator':
            called.append(request.get('context_read',False))
            if not request.get('context_read'):
                return {'context_request':{'pending_material_id':item['id'],'reason':'continue_pending'}}
            assert request['component']['pending_material_read_omitted']==item['id']
            assert 'pending_material_read' not in request['component']
            assert 'PENDING_LARGE_' not in request['prompt']
        return output_for(role,request)
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=run))
    assert result['events']==1 and result['processed_originals']==2 and called==[False,True]
    with Store(settings.database) as store:
        assert pending.entries(store.conn)[0]['status']=='open'
        assert [row[0] for row in store.conn.execute('SELECT raw_id FROM raw_processing ORDER BY raw_id')]==[3,4]
    async def forbidden(*args):pytest.fail('Unchanged over-budget pending was called again')
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=forbidden))['status']=='current'


def test_optional_pending_checks_agent_delivery_size(settings):
    item=retained(settings);ingest(settings,2)
    p.initialize(settings.database);batch=p.new_batch(settings.database,True)
    data=json.loads(batch['input_json']);routed=asyncio.run(p.route_batch(settings.database,batch,data,synthetic_runner))
    data=p.save_routing_snapshot(settings.database,batch,data,routed)
    component=data['components'][0];component['pending_materials']=pending.catalog(settings.database,component)
    component=pending.read_material(settings.database,component,item['id'])
    request=p.request_for(settings.database,batch,'event_curator',component=component,context_read=True)
    limit=len(request['prompt'])+len(request['rules'])
    save_settings(settings.database,{'pipeline':{'max_prompt_chars':limit}})
    assert p.context_request_fits(settings.database,batch,request,'event_curator:0:context',synthetic_runner)
    assert not p.context_request_fits(settings.database,batch,request,'event_curator:0:context',None)

def deferred_preview(settings, expected_ids=(1,2)):
    from fastapi.testclient import TestClient
    from serein.api.http import create_app
    result=deferred_cut(settings,expected_ids)
    client=TestClient(create_app(settings,token='synthetic',live=True),headers={'Authorization':'Bearer synthetic'})
    item,=client.get('/v1/pipeline/status').json()['pending_materials']
    assert item['resume_requires_replan'] and item['can_skip']
    body={'batch_id':result['batch_id']}
    preview=client.post('/v1/pipeline/recovery-preview',json=body).json()
    assert preview['originals']==2 and not preview['can_rebatch']
    return client,{**body,'deferred_revision':preview['deferred_revision'],'confirm':'SKIP_PIPELINE_BATCH'}


def test_skip_deferred_http(settings,monkeypatch):
    from serein.extensions import pipeline_recovery as recovery
    from serein.compat.raw_archive import raw_archive
    raw_archive(settings).ingest([
        {'source_event_id':str(i),'session_id':'published','role':role,'text':'Earlier synthetic event',
         'created_at':f'2024-12-01T00:0{i}:00Z'} for i,role in enumerate(('user','assistant'))],source='test')
    assert asyncio.run(p.advance(settings.database,include_recent=True,runner=synthetic_runner))['events']==1
    client,body=deferred_preview(settings,(3,4))
    path='/v1/pipeline/skip-batch'
    monkeypatch.setattr(p,'job',lambda *args,**kwargs:pytest.fail('model requested'))
    def snapshot():
        with Store(settings.database,read_only=True) as store:
            return [[tuple(r) for r in store.conn.execute('SELECT * FROM '+table+' ORDER BY rowid')]
                    for table in ('raw_events','pipeline_jobs','pipeline_attempts','pipeline_routes',
                                  'pipeline_route_provenance','fact_events')]
    before=snapshot()
    assert client.post(path,json={**body,'confirm':''}).status_code==400
    assert client.post(path,json={**body,'deferred_revision':'stale'}).is_client_error
    assert client.post(path,json={'batch_id':body['batch_id'],'confirm':body['confirm']}).is_client_error
    assert client.post('/v1/pipeline/rebatch',json={**body,'confirm':'REBATCH_PIPELINE_BATCH','max_input_chars':2000}).is_client_error
    assert client.post(path,json=body).json()['skipped_originals']==2
    assert client.post(path,json=body).is_client_error
    assert snapshot()==before
    item,=client.get('/v1/pipeline/status').json()['pending_materials']
    assert item['status']=='resolved_skipped' and not item['can_skip']
    with Store(settings.database) as store:
        assert [tuple(r) for r in store.conn.execute('SELECT raw_id,outcome FROM raw_processing WHERE raw_id>2 ORDER BY raw_id')]==[
            (3,'manual_skip'),(4,'manual_skip')]
        batch,=store.conn.execute('SELECT * FROM pipeline_batches WHERE id=?',(body['batch_id'],))
        assert batch['status']=='done'
        data=json.loads(batch['input_json'])
        assert recovery.recover_cached_routes(settings.database,data,data['routing_result']['assignments'])
    assert p.new_batch(settings.database,True) is None


@pytest.mark.parametrize('change',[
    "UPDATE pipeline_pending_materials SET status='running'",
    "UPDATE pipeline_pending_materials SET source_ids_json='[1]'",
    "UPDATE pipeline_batches SET status='pending'",
    "UPDATE pipeline_batches SET result_json=json_set(result_json,'$.processed_originals',1)",
    "INSERT INTO raw_processing VALUES (1,'other','settled')",
    "INSERT INTO pipeline_jobs SELECT 'writer',id,'event_writer:0:0','{}',NULL FROM pipeline_batches",
    "UPDATE pipeline_route_provenance SET batch_id='missing'",
    "INSERT INTO fact_event_settlement_operations SELECT id,'synthetic','{}','2025-01-01' FROM pipeline_batches",
    "UPDATE pipeline_pending_materials SET source_ids_json='[1,2,2]'",
    "UPDATE pipeline_routes SET route_json='{}'",
    "UPDATE pipeline_jobs SET request_json='{}' WHERE role='event_curator:0'",
    "DELETE FROM pipeline_jobs WHERE role='event_curator:0'",
    """INSERT INTO pipeline_batches(id,scope,input_json,status) VALUES ('other','other','{}','pending');
       INSERT INTO pipeline_jobs VALUES ('reader','other','event_curator:0','{}','{"adopt_pending_material_ids":[1]}')""",
    "UPDATE raw_events SET text='different' WHERE id=1",
    "INSERT INTO pipeline_batches(id,scope,input_json,status) SELECT 'other',scope,input_json,'pending' FROM pipeline_batches",
    """INSERT INTO pipeline_batches(id,scope,input_json,status) VALUES ('other','other','{}','waiting_materials');
       INSERT INTO pipeline_jobs VALUES ('reader','other','event_curator:0','{}','{"context_request":{"pending_material_id":1}}')""",
])
def test_deferred_skip_rechecks_after_preview(settings,change):
    client,body=deferred_preview(settings)
    with Store(settings.database) as store:
        store.conn.executescript(change)
    assert client.post('/v1/pipeline/skip-batch',json=body).is_client_error
    with Store(settings.database) as store:
        assert not store.conn.execute("SELECT 1 FROM raw_processing WHERE outcome='manual_skip'").fetchone()
        assert not store.conn.execute("SELECT 1 FROM pipeline_pending_materials WHERE status='resolved_skipped'").fetchone()


def test_deferred_skip_rollback_and_concurrent_confirmation(settings):
    from concurrent.futures import ThreadPoolExecutor
    client,body=deferred_preview(settings)
    path='/v1/pipeline/skip-batch'
    with Store(settings.database) as store:
        store.conn.execute("""CREATE TRIGGER stop_close BEFORE UPDATE OF status ON pipeline_pending_materials
            WHEN NEW.status='resolved_skipped' BEGIN SELECT RAISE(ABORT,'synthetic rollback'); END""")
    assert client.post(path,json=body).status_code==503
    with Store(settings.database) as store:
        assert not store.conn.execute('SELECT 1 FROM raw_processing').fetchone()
        assert pending.entries(store.conn)[0]['can_skip']
        store.conn.execute('DROP TRIGGER stop_close')
    with ThreadPoolExecutor(2) as pool:
        responses=list(pool.map(lambda _:client.post(path,json=body),range(2)))
    assert sum(r.json().get('status')=='skipped_batch' for r in responses)==1
    with Store(settings.database) as store:
        assert store.conn.execute("SELECT count(*) FROM raw_processing WHERE outcome='manual_skip'").fetchone()[0]==2


def test_deferred_skip_after_runtime_upgrade(settings,monkeypatch):
    from serein.extensions import pipeline_recovery as recovery
    result=deferred_cut(settings)
    monkeypatch.setattr(p,'runtime_revision',lambda:'synthetic-upgrade')
    preview=recovery.recovery_preview(settings.database,result['batch_id'])
    receipt=asyncio.run(recovery.recover_batch(settings.database,result['batch_id'],'skip','SKIP_PIPELINE_BATCH',
                                               deferred_revision=preview['deferred_revision']))
    assert receipt['skipped_originals']==2


def test_deferred_skip_excludes_unanswered_tail(settings):
    from serein.compat.raw_archive import raw_archive
    from serein.extensions import pipeline_recovery as recovery
    ingest(settings)
    raw_archive(settings).ingest([{'source_event_id':'tail','session_id':'books','role':'user',
                                   'text':'New question','created_at':'2025-01-01T00:02:00Z'}],source='test')
    save_settings(settings.database,{'pipeline':{'round_gate_enabled':True}})
    result=asyncio.run(p.advance(settings.database,include_recent=True,runner=deferred_one_round))
    preview=recovery.recovery_preview(settings.database,result['batch_id'])
    assert preview['originals']==2
    asyncio.run(recovery.recover_batch(settings.database,result['batch_id'],'skip','SKIP_PIPELINE_BATCH',
                                       deferred_revision=preview['deferred_revision']))
    with Store(settings.database) as store:
        assert not store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id=3').fetchone()
        assert store.conn.execute('SELECT count(*) FROM pipeline_routes').fetchone()[0]==3
