"""Conservative first-batch isolation using ordinary durable batch receipts."""
from copy import deepcopy
import json

from ..core.store import Store, Conflict, encode, digest, now


def group_id(parent_id,component):
    from . import pipeline as p
    from .pipeline_recovery import _message_key
    originals=[_message_key(m) for m in sorted(component['context_messages'],key=lambda m:m['id'])]
    return digest(encode([parent_id,p._component_signature([component]),originals]))


def freeze(database, batch, data):
    from . import pipeline as p
    if data.get('isolated_groups') or data.get('isolation_parent'):
        return False
    parts = data.get('components', [])
    # No previous/context/adoptable material means a failed model cannot hide a
    # dependency on a sibling. All richer/legacy contracts use the old path.
    if (len(parts) < 2 or data.get('tracks') or data.get('recent') or data.get('parked')
            or data.get('resume_pending_id') or data.get('rebatch_of')
            or data.get('rebuild_of') or data.get('isolation_detached_from')
            or data['input_policy'].get('round_gate_enabled')):
        return False
    seen = set(); tracks = set()
    for c in parts:
        ids = {m['id'] for m in c['messages']}
        if (not ids or seen & ids or tracks.intersection(c['track_ids'])
                or len(c['track_ids']) != 1 or c.get('context_edges')
                or c.get('base_event_candidates') or c.get('base_event_candidate_overflow')
                or c.get('parked_context_source_ids')
                or {m['id'] for m in c['context_messages']} != ids
                or any(m.get('metadata', {}).get('attachments') for m in c['context_messages'])
                or any(u.get('routing_role') != 'primary_activity'
                       or not set(u['source_message_ids']).issubset(ids) for u in c['memberships'])):
            return False
        seen.update(ids); tracks.update(c['track_ids'])
    if seen != {m['id'] for m in data['routing_messages']}:
        return False
    if any(not any({m['id'] for m in unit}.issubset({m['id'] for m in c['messages']}) for c in parts)
           for unit in p.dialogue_units(data['routing_messages'])):
        return False
    with Store(database) as store, store.transaction(immediate=True):
        if store.conn.execute("SELECT 1 FROM pipeline_pending_materials WHERE status IN ('open','running')").fetchone():
            return False
        if store.conn.execute("SELECT 1 FROM pipeline_jobs WHERE batch_id=? AND role NOT LIKE 'track_router%'", (batch['id'],)).fetchone():
            return False
        manifest = []
        for c in parts:
            ids = sorted(m['id'] for m in c['messages'])
            identity = group_id(batch['id'],c)
            child_id = 'pipeline:group:' + identity
            child = deepcopy(data)
            child.update(messages=c['messages'], components=[c], isolation_parent=batch['id'], isolation_group_id=identity)
            store.conn.execute('INSERT INTO pipeline_batches(id,scope,input_json) VALUES (?,?,?)',
                               (child_id, batch['scope'], encode(child)))
            manifest.append({'batch_id': child_id, 'source_ids': ids, 'group_id': identity})
        data['isolated_groups'] = manifest
        store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?', (encode(data), batch['id']))
    return True


async def advance(database, batch, data, runner):
    from . import pipeline as p
    routed=p.validate_routing_result(data,data.get('routing_result'))
    if p._component_signature(data['components'])!=p._component_signature(p.components(database,data,routed,include_materials=False)):
        raise p.RoutingRecoveryError('Isolation parent ownership changed')
    expected={group_id(batch['id'],c) for c in data['components']}
    if expected!={entry['group_id'] for entry in data['isolated_groups']} or len(expected)!=len(data['isolated_groups']):
        raise p.RoutingRecoveryError('Isolation manifest no longer covers its frozen components')
    # This parent remains the original scope head, including after a crash.
    with Store(database, read_only=True) as store:
        if not store.conn.execute('SELECT 1 FROM pipeline_batches b WHERE b.id=? AND '+p.SCOPE_HEAD, (batch['id'],)).fetchone():
            raise p.RoutingRecoveryError('Isolation parent is not the scope head')
    results = []
    for entry in data['isolated_groups']:
        with Store(database, read_only=True) as store:
            row = store.conn.execute('SELECT * FROM pipeline_batches WHERE id=?', (entry['batch_id'],)).fetchone()
            if row is None:
                raise p.RoutingRecoveryError('Missing isolated frozen batch')
            child = dict(row); frozen = json.loads(child['input_json'])
            receipt=json.loads(child['result_json'] or '{}').get('isolation_receipt')
            if child['status']=='done':
                if receipt!={'parent':batch['id'],'group_id':entry['group_id'],'source_ids':entry['source_ids']}:
                    raise p.RoutingRecoveryError('Missing isolated settlement receipt')
            elif (frozen.get('isolation_parent') != batch['id'] or frozen.get('isolation_group_id') != entry['group_id']
                    or sorted(m['id'] for m in frozen['messages']) != entry['source_ids']
                    or len(frozen.get('components',[]))!=1
                    or group_id(batch['id'],frozen['components'][0])!=entry['group_id']):
                raise p.RoutingRecoveryError('Isolated frozen ownership changed')
        if child['status'] == 'pending':
            try:
                result = await p._advance_frozen(database, runner=runner, _isolated_batch=child)
            except p.StageOutputError as error:
                result = {'status': 'pending', 'reason': str(error), 'group_local_failure': True}
        else:
            result = json.loads(child['result_json'] or '{}')
        results.append({'batch_id': child['id'], **result})
        if result.get('status') == 'awaiting_agent':
            return result
        if child['status'] != 'done' and result.get('status') not in ('processed', 'current') and not result.get('group_local_failure'):
            # Global/config/route/media failures keep their boundary. Never
            # reinterpret them as group-local output failures on replay.
            return hold(database, batch, results)
    with Store(database) as store, store.transaction(immediate=True):
        states = [store.conn.execute('SELECT status,result_json FROM pipeline_batches WHERE id=?',
                                    (e['batch_id'],)).fetchone() for e in data['isolated_groups']]
        receipts=[json.loads(r['result_json'] or '{}') for r in states]
        waiting = any(r['status'] == 'waiting_materials' for r in states)
        complete = all(r['status'] == 'done' for r in states)
        pending = sum(not store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id=?', (m['id'],)).fetchone()
                      for m in data['messages'])
        result = {'status': 'processed' if complete else 'retained' if waiting else 'pending',
                  'batch_id': batch['id'], 'events': sum(r.get('events',0) for r in receipts),
                  'pending': pending, 'groups': results,
                  'reason': 'Independent groups settled; failed groups remain reserved' if not complete else ''}
        for key in ('processed_originals','skipped','deferred'):
            result[key]=sum(r.get(key,0) for r in receipts)
        for key in ('protected_deferrals','no_new_source_deferrals','candidate_overflow_deferrals',
                    'bridge_only_skips','curator_omission_deferrals','image_deferrals','missing_images'):
            result[key]=[entry for r in receipts for entry in r.get(key,[])]
        result['retained_materials']=bool(pending)
        if result['events']:
            note=f"同批已保存 {result['events']} 条事件"
            for e in data['isolated_groups']:
                row=store.conn.execute("SELECT id,reason FROM pipeline_pending_materials WHERE batch_id=? AND status='open'",(e['batch_id'],)).fetchone()
                if row and note not in row['reason']:
                    store.conn.execute('UPDATE pipeline_pending_materials SET reason=? WHERE id=?',(row['reason']+'；'+note,row['id']))
        store.conn.execute('UPDATE pipeline_batches SET status=?,result_json=? WHERE id=?',
                           ('done' if complete else 'paused_failure' if waiting else 'pending', encode(result), batch['id']))
    return result


def hold(database, batch, results):
    result = {'status': 'retained', 'batch_id': batch['id'], 'groups': results,
              'reason': 'Isolation stopped at a non-local failure; resume its retained material first'}
    with Store(database) as store:
        store.conn.execute("UPDATE pipeline_batches SET status='paused_failure',result_json=? WHERE id=?", (encode(result), batch['id']))
    return result


def recovery_plan(store,parent_id):
    """Validate the original partition and receipts without mutating a preview."""
    from . import pipeline as p
    from .pipeline_recovery import _message_key
    parent=store.conn.execute('SELECT rowid AS queue_order,* FROM pipeline_batches WHERE id=?',(parent_id,)).fetchone()
    if parent is None:raise Conflict('Missing isolation parent')
    if parent['status']=='done':return None
    data=json.loads(parent['input_json'])
    if not data.get('isolated_groups') or parent['status'].startswith('superseded_'):
        raise Conflict('Isolation recovery has already changed; refresh its material')
    if not store.conn.execute('SELECT 1 FROM pipeline_batches b WHERE b.id=? AND '+p.SCOPE_HEAD,(parent_id,)).fetchone():
        raise Conflict('Earlier work in this chat must finish before isolation recovery')
    originals={m['id']:m for m in data['messages']};covered=set();active=[];completed=[]
    for entry in data['isolated_groups']:
        ids=set(entry['source_ids'])
        if not ids or covered & ids or not ids.issubset(originals):raise Conflict('Isolation partition changed')
        covered.update(ids)
        row=store.conn.execute('SELECT rowid AS queue_order,* FROM pipeline_batches WHERE id=?',(entry['batch_id'],)).fetchone()
        if row is None:raise Conflict('Missing isolated material')
        frozen=json.loads(row['input_json'])
        if row['status']=='done':
            receipt=json.loads(row['result_json'] or '{}').get('isolation_receipt')
            if receipt!={'parent':parent_id,'group_id':entry['group_id'],'source_ids':entry['source_ids']}:
                raise Conflict('Completed isolated receipt changed')
            completed.append(row['id']);continue
        if (row['status'].startswith('superseded_') or frozen.get('isolation_parent')!=parent_id
                or frozen.get('isolation_group_id')!=entry['group_id']
                or {m['id'] for m in frozen['messages']}!=ids
                or len(frozen.get('components',[]))!=1
                or group_id(parent_id,frozen['components'][0])!=entry['group_id']):
            raise Conflict('Active isolated material changed')
        for key in ids:
            raw=store.conn.execute('SELECT * FROM raw_events WHERE id=?',(key,)).fetchone()
            if raw is None or _message_key(p.message(raw))!=_message_key(originals[key]):raise Conflict('Retained original changed')
            if store.conn.execute('SELECT 1 FROM raw_processing WHERE raw_id=?',(key,)).fetchone():raise Conflict('Retained original already settled')
        active.append(dict(row))
    if covered!=set(originals):raise Conflict('Isolation partition no longer covers its originals')
    return dict(parent),data,active,completed


def recovery_head(store,batch_id,data):
    parent_id=data.get('isolation_parent')
    if not parent_id:return False
    plan=recovery_plan(store,parent_id)
    return bool(plan and plan[2] and plan[2][0]['id']==batch_id)


def parent_recovery_data(store,parent_id):
    plan=recovery_plan(store,parent_id)
    if not plan or not plan[2]:raise Conflict('No unfinished isolation groups to recover')
    parent,data,active,completed=plan
    ids={m['id'] for child in active for m in json.loads(child['input_json'])['messages']}
    fresh=deepcopy(data)
    fresh['messages']=[m for m in data['messages'] if m['id'] in ids]
    fresh['routing_messages']=[m for m in data['routing_messages'] if m['id'] in ids]
    fresh['parked']=[]
    fresh['isolation_detached_from']={'parent_batch_id':parent_id,'active_batch_ids':[c['id'] for c in active]}
    fresh.pop('isolated_groups',None);fresh.pop('components',None);fresh.pop('routing_result',None)
    return fresh,active,completed


def detach_for_recovery(store,batch_id):
    """Atomically hand unfinished groups to the existing serial recovery queue.

    Called inside the SAME transaction as explicit replacement/reset. Completed
    groups and their operation IDs, Events, receipts and jobs remain untouched.
    """
    row=store.conn.execute('SELECT input_json FROM pipeline_batches WHERE id=?',(batch_id,)).fetchone()
    data=json.loads(row[0]) if row else {}
    if not data.get('isolation_parent'):return
    plan=recovery_plan(store,data['isolation_parent'])
    if plan is None:return
    parent,frozen,active,completed=plan
    if not active or active[0]['id']!=batch_id:raise Conflict('Recover the earlier retained group first')
    for child in active:
        material=json.loads(child['input_json'])
        material['isolation_detached_from']={'parent_batch_id':parent['id'],'group_id':material.pop('isolation_group_id')}
        material.pop('isolation_parent')
        material['queue_order']=frozen.get('queue_order',parent['queue_order'])
        material['recovery_path']=frozen.get('recovery_path','')+f"group/{child['queue_order']:016d}/"
        store.conn.execute('UPDATE pipeline_batches SET input_json=? WHERE id=?',(encode(material),child['id']))
    audit={'status':'superseded_repair','recovery_action':'detach_isolated_groups','confirmed_at':now(),
           'replacement_batch_ids':[c['id'] for c in active],'completed_batch_ids':completed,
           'previous_result':json.loads(parent['result_json'] or '{}')}
    store.conn.execute("UPDATE pipeline_batches SET status='superseded_repair',result_json=? WHERE id=?",(encode(audit),parent['id']))


def retry_parent(database,parent_id):
    """Explicit retry resets only unfinished group jobs, in one transaction."""
    from . import pipeline as p
    with Store(database) as store,store.transaction(immediate=True):
        plan=recovery_plan(store,parent_id)
        if not plan or plan[0]['status']!='paused_failure':raise Conflict('Isolation retry state changed; refresh')
        parent,data,active,_=plan
        if data.get('runtime_revision')!=p.runtime_revision():raise Conflict('Runtime changed; explicitly rebuild the retained groups')
        for child in active:
            frozen=json.loads(child['input_json'])
            if child['status'] not in ('pending','paused_failure','waiting_materials') or frozen.get('runtime_revision')!=p.runtime_revision():
                raise Conflict('Retained group requires explicit repair rather than retry')
        for child in active:
            jobs=store.conn.execute("SELECT id FROM pipeline_jobs WHERE batch_id=? AND (output_json IS NULL OR json_extract(output_json,'$._host_curator_omission') IS NOT NULL)",(child['id'],)).fetchall()
            for job in jobs:
                number=store.conn.execute('SELECT count(*)+1 FROM pipeline_attempts WHERE job_id=?',(job['id'],)).fetchone()[0]
                store.conn.execute('INSERT INTO pipeline_attempts(job_id,attempt,created_at,output_text,error) VALUES (?,?,?,?,?)',
                                   (job['id'],number,now(),'','curator_omission_retry_reset'))
                store.conn.execute('UPDATE pipeline_jobs SET output_json=NULL WHERE id=?',(job['id'],))
            store.conn.execute('DELETE FROM pipeline_job_failures WHERE job_id IN (SELECT id FROM pipeline_jobs WHERE batch_id=? AND output_json IS NULL)',(child['id'],))
            store.conn.execute("UPDATE pipeline_batches SET status='pending',result_json=NULL WHERE id=?",(child['id'],))
            store.conn.execute("UPDATE pipeline_pending_materials SET status='running',updated_at=? WHERE batch_id=? AND status='open'",(now(),child['id']))
        store.conn.execute("UPDATE pipeline_batches SET status='pending',result_json=NULL WHERE id=?",(parent_id,))
    return {'status':'resumed','batch_id':parent_id}
