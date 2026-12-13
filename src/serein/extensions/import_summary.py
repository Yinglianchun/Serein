"""Select a file-local frame without touching the global repair/continuation queue."""
import json
from datetime import datetime

from ..core.store import Store, digest, encode
from . import pipeline as p


def _fresh_ordinal(conn,scope):
    # Track IDs are also used for historical context reads. Include dangling
    # receipts, even when the corresponding card is no longer available.
    prefix='session_'+scope+'_track_*'
    ids=conn.execute("""SELECT id FROM pipeline_tracks WHERE id GLOB ?
        UNION SELECT track_id FROM pipeline_track_events WHERE track_id GLOB ?
        UNION SELECT json_extract(route_json,'$.primary_track_id') FROM pipeline_routes
            WHERE json_extract(route_json,'$.primary_track_id') GLOB ?
        UNION SELECT j.value FROM pipeline_routes r,json_each(r.route_json,'$.context_track_ids') j
            WHERE j.value GLOB ?""",(prefix,)*4)
    return p.track_state.next_ordinal(scope,({'track_id':row[0]} for row in ids))


def _select(store,upload_id,policy):
    conn=store.conn
    now=datetime.now(p.TZ)
    if not conn.execute("""SELECT 1 FROM pipeline_import_boundaries b JOIN file_imports f ON f.id=b.upload_id
            WHERE b.upload_id=? AND b.released=1 AND f.cursor=f.total""",(upload_id,)).fetchone():
        return None,'文件尚未完成导入或放行。'
    scopes=conn.execute("""SELECT r.source,r.session_id FROM raw_events r
        WHERE json_extract(r.metadata_json,'$.import_upload_id')=?
        AND NOT EXISTS (SELECT 1 FROM raw_processing x WHERE x.raw_id=r.id)
        GROUP BY r.source,r.session_id ORDER BY min(r.id)""",(upload_id,)).fetchall()
    note='此文件没有待整理的原话。'
    if not scopes and conn.execute("""SELECT 1 FROM raw_processing x JOIN raw_events r ON r.id=x.raw_id
            WHERE x.outcome='auto_boundary' AND json_extract(r.metadata_json,'$.import_upload_id')=? LIMIT 1""",
            (upload_id,)).fetchone():
        return None,'此文件剩余原话受自动摘要启用边界保护，本次没有恢复原话。'
    for source,session in scopes:
        scope=p.track_state.scope_for(source,session)
        held=conn.execute("SELECT b.* FROM pipeline_batches b WHERE b.scope=? AND b.status IN ("+
                          p.UNFINISHED+") ORDER BY "+p.QUEUE_ORDER+" LIMIT 1",(scope,)).fetchone()
        if conn.execute("SELECT 1 FROM pipeline_pending_materials WHERE scope=? AND status IN ('open','running')",
                        (scope,)).fetchone():
            note='同一会话有待处理材料，请先在原话整理中处理。'
            continue
        # Stop at the first foreign envelope. Filtering by upload in SQL here
        # would splice replies across gaps or overtake an earlier conversation.
        rows=p.pending_session_messages(conn,source,session,""" AND NOT EXISTS (
            SELECT 1 FROM pipeline_import_boundaries b WHERE b.released=0
            AND b.upload_id=json_extract(r.metadata_json,'$.import_upload_id'))""")
        def ready():
            nonlocal note
            for unit in p.iter_dialogue_units(rows):
                if any(m['metadata'].get('import_upload_id')!=upload_id for m in unit):
                    note='同一会话有其他来源的待整理原话，不能跨文件拆分或跳过。'
                    break
                if not p.dialogue_unit_is_complete(unit) or any(datetime.fromisoformat(m['created_at'])>now for m in unit):
                    note='此文件暂时没有稳定的对话单元，请等待完整回复。'
                    break
                yield from unit
        messages=next(p.frames_with_lookahead(ready(),policy['max_input_chars']),([],None))[0]
        if held:
            data=json.loads(held['input_json'])
            # Only resume an unchanged file-local pending plan (e.g. Agent
            # handoff). Global plans can have foreign prompts even when every
            # primary message belongs to this upload.
            if (held['status']=='pending' and data.get('summary_upload_id')==upload_id
                    and not any(data.get(k) for k in ('rebatch_of','rebuild_of','resume_pending_id','isolation_parent'))
                    and messages and messages==data['routing_messages']==data['messages']
                    and not data['recent'] and not data['tracks'] and not data['parked']
                    # Router persists new cards before handing off to Curator.
                    and data.get('routing_result',data)['next_track_ordinal']==_fresh_ordinal(conn,scope)
                    and not any(c.get('base_event_candidates') or c.get('pending_materials')
                                or any(m not in messages for m in c['context_messages'])
                                for c in data.get('components',[]))):
                return dict(held),None
            note='同一会话有冻结批次，无法仅整理此文件。请先在原话整理中检查该批次。'
            continue
        if not messages:continue
        ids=encode([m['id'] for m in messages])
        if conn.execute("SELECT 1 FROM pipeline_routes WHERE raw_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                        (ids,)).fetchone():
            note='此文件已有归线记录，无法安全地独立整理，请在原话整理中检查。'
            continue
        if conn.execute("""SELECT 1 FROM pipeline_batches b,
                json_each(b.result_json,'$.curator_omission_deferrals') d,
                json_each(d.value,'$.deferred_source_message_ids') i
                WHERE b.scope=? AND b.status='done' AND json_extract(b.input_json,'$.day')=?
                AND i.value IN (SELECT value FROM json_each(?)) LIMIT 1""",(scope,now.date().isoformat(),ids)).fetchone():
            note='此文件有今天已暂缓的材料，本次不会重复请求。'
            continue
        data={'summary_upload_id':upload_id,'contract':p.CONTRACT,'runtime_revision':p.runtime_revision(),
              'input_policy':{**policy,'event_history_enabled':False},'scope':scope,'source':source,
              'messages':messages,'routing_messages':messages,'parked':[],'tracks':[],'recent':[],
              'next_track_ordinal':_fresh_ordinal(conn,scope),'ignore_route_cache':True,
              'day':now.date().isoformat(),'settlement_watermark':now.isoformat()}
        key='pipeline:'+digest(encode(data))
        conn.execute('INSERT INTO pipeline_batches(id,scope,input_json) VALUES (?,?,?)',(key,scope,encode(data)))
        return dict(conn.execute('SELECT * FROM pipeline_batches WHERE id=?',(key,)).fetchone()),None
    return None,note


async def advance_file(database,upload_id,*,runner=None):
    with p.execution(database):
        p.initialize(database)
        policy=p.read_settings(database)['pipeline']
        with Store(database) as store,store.transaction(immediate=True):
            batch,note=_select(store,upload_id,policy)
        if not batch:return {'status':'current','note':note}
        return await p._advance_frozen(database,include_recent=True,runner=runner,_isolated_batch=batch)
