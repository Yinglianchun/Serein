import asyncio
import json
import pytest
from fastapi.testclient import TestClient
from serein.config import Settings
from serein.bootstrap import initialize
from serein.api.http import create_app
from serein.imports import parse_file,stage,advance_import
from serein.core.store import Store
from serein.deployment import save_settings
from serein.extensions.pipeline import advance
from serein.import_tagging import process

NAMES={'user_name':'Nori','ai_name':'Atlas'}

@pytest.fixture
def settings(tmp_path):
    value=Settings(tmp_path/'memory.db',tmp_path/'index.db',writable=True)
    initialize(value);return value

def messages(count=2):
    return {'id':'original-session','messages':[{'id':f'm{i}','role':'user' if i%2==0 else 'assistant',
        'content':f'  original {i}\n','timestamp':1700000000+i} for i in range(count)]}


def test_cancel_inspection_and_undo_partial_import(settings):
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    body={'filename':'history.json','content':json.dumps(messages(5))}
    with client:
        response=client.post('/v1/imports/inspect',json=body)
        assert response.status_code==200,response.text
        preview=response.json()
        assert preview['unstaged'] and preview['total']==5
        assert client.get('/v1/imports').json()['items']==[]
        assert client.post('/v1/imports/inspect',json={**body,'content':'{'}).status_code==400
    first=stage(settings.database,json.dumps(messages(1)),'earlier.json','auto',False)
    advance_import(settings,first['id'])
    job=client.post('/v1/imports/preview',json=body).json()
    key=job['id'];path='/v1/imports/'+key
    advance_import(settings,key,batch_size=3)
    scope=client.post(path+'/undo-preview').json()
    assert (scope['originals'],scope['duplicate'],scope['remaining'])==(2,1,2)
    assert client.post(path+'/undo',json={}).status_code==400
    client.post(path+'/continue')
    assert client.post(path+'/undo',json={'confirm':key,'preview':scope}).status_code==400
    client.post(path+'/pause')
    advance_import(settings,key,batch_size=1)
    assert client.post(path+'/undo',json={'confirm':key,'preview':scope}).status_code==400
    scope=client.post(path+'/undo-preview').json()
    assert scope['originals']==3
    assert client.post(path+'/undo',json={'confirm':key,'preview':scope}).json()==scope
    assert client.post(path+'/continue').status_code==400
    with Store(settings.database) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_events').fetchone()[0]==1
        assert store.conn.execute('SELECT count(*) FROM file_import_entries WHERE upload_id=?',(key,)).fetchone()[0]==0
        store.conn.execute("INSERT INTO raw_events_fts(raw_events_fts,rank) VALUES ('integrity-check',1)")
    stage(settings.database,body['content'],body['filename'],'auto',False)
    again=advance_import(settings,key)
    assert (again['inserted'],again['duplicate'])==(4,1)


def test_undo_matches_archived_text_after_whitespace_and_client_cleanup(settings):
    from serein.imports import undo_import
    db=settings.database
    data=messages(3)
    for row,text in zip(data['messages'],['Hello  there','\n  hello\n\n\nthere   ','before<attachment>skip</attachment>after']):
        row['content']=text
    content=json.dumps(data)
    key=stage(db,content,'spaces.json','auto',False)['id']
    advance_import(settings,key)
    with Store(db,read_only=True) as store:
        rows=store.conn.execute('SELECT id,text FROM raw_events ORDER BY id').fetchall()
        assert [row['text'] for row in rows]==['Hello there','hello\n\nthere','beforeafter']
    scope=undo_import(db,key)
    assert scope['original_ids']==[row['id'] for row in rows] and scope['scene_ids']==[]
    assert scope['originals']==3 and scope['kept']==0
    undo_import(db,key,expected=scope)
    with Store(db,read_only=True) as store:
        assert not store.conn.execute('SELECT 1 FROM raw_events').fetchone()
    stage(db,content,'spaces.json','auto',False)
    result=advance_import(settings,key)
    assert (result['inserted'],result['duplicate'])==(3,0)


def test_undo_preserves_shared_and_bound_originals(settings):
    from serein.imports import undo_import
    from serein.core.store import encode
    first=stage(settings.database,json.dumps(messages(4)),'a.json','auto',False)
    advance_import(settings,first['id'])
    other=stage(settings.database,json.dumps(messages(1)),'b.json','auto',False)
    advance_import(settings,other['id'])
    with Store(settings.database) as store:
        originals=store.conn.execute('SELECT * FROM raw_events ORDER BY id').fetchall()
        bound=originals[1]
        source=store.add_source(encode([bound['source'],bound['session_id'],bound['source_event_id']]),bound['text'])
        store.create('example','scene','标题','正文')
        store.bind('example',source)
    scope=undo_import(settings.database,first['id'])
    assert (scope['originals'],scope['kept'])==(2,2)
    undo_import(settings.database,first['id'],expected=scope)
    with Store(settings.database) as store:
        assert [r[0] for r in store.conn.execute('SELECT id FROM raw_events ORDER BY id')]==[r['id'] for r in originals[:2]]
    second_scope=undo_import(settings.database,other['id'])
    assert (second_scope['originals'],second_scope['duplicate'])==(1,0)
    undo_import(settings.database,other['id'],expected=second_scope)


def test_undo_does_not_admit_archived_rows_via_a_released_duplicate(settings):
    from serein.imports import release_imported_originals,undo_import
    db=settings.database
    first=stage(db,json.dumps(messages(4)),'first.json','auto',False)['id']
    advance_import(settings,first)
    other=messages(6)
    other['messages']=other['messages'][:2]+other['messages'][4:]
    second=stage(db,json.dumps(other),'second.json','auto',False)['id']
    advance_import(settings,second)
    release_imported_originals(db,second)
    with Store(db) as store:
        store.conn.execute("UPDATE raw_events SET text='edited' WHERE id=3")
        store.conn.execute("INSERT INTO raw_processing VALUES (3,'before','auto_boundary')")
        store.conn.execute("UPDATE raw_events SET text='edited again' WHERE id=4")
    scope=undo_import(db,first)
    assert scope['originals']==0 and scope['kept']==4
    undo_import(db,first,expected=scope)
    with Store(db,read_only=True) as store:
        assert store.conn.execute("SELECT count(*) FROM raw_processing WHERE outcome='archived_only'").fetchone()[0]==4
        assert [r[0] for r in store.conn.execute('SELECT text FROM raw_events WHERE id IN (3,4) ORDER BY id')]==['edited','edited again']
    assert router_texts(asyncio.run(advance(db,include_recent=True)))==['  original 4\n','  original 5\n']


def test_undo_keeps_messages_frozen_in_pending_event(settings):
    from serein.imports import release_imported_originals,undo_import
    key=stage(settings.database,json.dumps(messages(4)),'pending.json','auto',False)['id']
    advance_import(settings,key)
    release_imported_originals(settings.database,key)
    task=asyncio.run(advance(settings.database,include_recent=True))
    scope=undo_import(settings.database,key)
    assert task.get('job_id') and scope['kept']==4 and scope['originals']==0
    undo_import(settings.database,key,expected=scope)
    with Store(settings.database) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_events').fetchone()[0]==4
        assert store.conn.execute('SELECT count(*) FROM pipeline_jobs WHERE id=?',(task['job_id'],)).fetchone()[0]==1


@pytest.mark.parametrize('state',['open','running'])
def test_undo_does_not_reassign_a_pending_items_frozen_originals(settings,state):
    from serein.imports import release_imported_originals,undo_import
    from serein.extensions.pipeline_pending import retain
    db=settings.database
    key=stage(db,json.dumps(messages(4)),'first.json','auto',False)['id']
    advance_import(settings,key)
    duplicate=stage(db,json.dumps(messages(2)),'other.json','auto',False)['id']
    advance_import(settings,duplicate)
    release_imported_originals(db,key)
    task=asyncio.run(advance(db,include_recent=True))
    preview=undo_import(db,key)
    with Store(db) as store:
        batch=store.conn.execute("""SELECT b.* FROM pipeline_batches b JOIN pipeline_jobs j
            ON b.id=j.batch_id WHERE j.id=?""",(task['job_id'],)).fetchone()
        retain(store.conn,batch,json.loads(batch['input_json']),[1,2],'test')
        store.conn.execute('UPDATE pipeline_pending_materials SET status=?',(state,))
    with pytest.raises(ValueError,match='待办'):
        undo_import(db,key)
    with pytest.raises(ValueError,match='待办'):
        undo_import(db,key,expected=preview)
    with Store(db,read_only=True) as store:
        assert store.conn.execute("SELECT json_extract(metadata_json,'$.import_upload_id') FROM raw_events WHERE id=1").fetchone()[0]==key
        assert store.conn.execute('SELECT duplicate FROM file_imports WHERE id=?',(duplicate,)).fetchone()[0]==2


def test_undo_operit_preserves_edits_and_reimports_archived_scene(settings):
    from serein.imports import undo_import
    data=operit()
    data['memories']+=operit('second','other')['memories']
    content=json.dumps(data)
    key=stage(settings.database,content,'scenes.json','operit',True)['id']
    assert advance_import(settings,key)['inserted']==2
    with Store(settings.database) as store:
        edited=store.conn.execute('SELECT id FROM documents ORDER BY rowid LIMIT 1').fetchone()[0]
        store.revise(edited,expected_revision=1,title='编辑后',body_md='新的正文')
    scope=undo_import(settings.database,key)
    assert (scope['archived_scenes'],scope['kept'])==(1,1)
    undo_import(settings.database,key,expected=scope)
    with Store(settings.database) as store:
        assert store.read(edited)['lifecycle']=='active'
        assert store.conn.execute("SELECT count(*) FROM documents WHERE lifecycle='archived'").fetchone()[0]==1
    stage(settings.database,content,'scenes.json','operit',True)
    result=advance_import(settings,key)
    assert (result['inserted'],result['failed'])==(1,1)
    with Store(settings.database) as store:
        assert store.conn.execute("SELECT count(*) FROM documents WHERE lifecycle='active'").fetchone()[0]==2


def test_undo_legacy_operit_transfers_shared_scene(settings):
    from serein.imports import undo_import
    content=json.dumps(operit())
    owner=stage(settings.database,content,'first.json','auto',False)['id']
    advance_import(settings,owner)
    with Store(settings.database) as store:
        store.conn.execute("UPDATE file_import_entries SET entry_json=json_remove(entry_json,'$.scene_inserted')")
    other=stage(settings.database,content+' ','second.json','auto',False)['id']
    assert advance_import(settings,other)['duplicate']==1
    scope=undo_import(settings.database,owner)
    assert (scope['archived_scenes'],scope['kept'])==(0,1)
    undo_import(settings.database,owner,expected=scope)
    scope=undo_import(settings.database,other)
    assert (scope['archived_scenes'],scope['duplicate'])==(1,0)
    undo_import(settings.database,other,expected=scope)


@pytest.mark.parametrize('protection',['favorite','user','assistant','resume'])
def test_undo_preserves_later_scene_selections_and_annotations(settings,protection):
    from serein.core.personal import Personal
    from serein.imports import undo_import
    data=operit()
    data['memories']+=operit('second','other')['memories']
    key=stage(settings.database,json.dumps(data),'two.json','operit',False)['id']
    advance_import(settings,key)
    previous=undo_import(settings.database,key)
    assert previous['archived_scenes']==2
    with Store(settings.database,read_only=True) as store:
        first,second=[r[0] for r in store.conn.execute("SELECT id FROM documents ORDER BY rowid")]
    if protection=='favorite':
        Personal(settings.database).save('favorite',second,{'favorite':True},document_id=second)
    elif protection=='resume':
        save_settings(settings.database,{'resume':{'selected_memories':True,'selected_ids':[second]}})
    else:
        Personal(settings.database).annotate(second,'合成批注',role=protection)
    with pytest.raises(ValueError,match='重新查看撤销范围'):
        undo_import(settings.database,key,expected=previous)
    with Store(settings.database,read_only=True) as store:
        assert store.read(first)['lifecycle']==store.read(second)['lifecycle']=='active'
    current=undo_import(settings.database,key)
    assert (current['archived_scenes'],current['kept'])==(1,1)
    undo_import(settings.database,key,expected=current)
    with Store(settings.database,read_only=True) as store:
        assert store.read(first)['lifecycle']=='archived'
        assert store.read(second)['lifecycle']=='active'


def test_undo_rejects_same_count_after_favorite_moves_to_another_scene(settings):
    from serein.core.personal import Personal
    from serein.imports import undo_import
    db=settings.database
    data=operit()
    data['memories']+=operit('second','other')['memories']
    key=stage(db,json.dumps(data),'two.json','operit',False)['id']
    advance_import(settings,key)
    first,second=undo_import(db,key)['scene_ids']
    personal=Personal(db)
    personal.save('favorite',first,{'favorite':True},document_id=first)
    before=undo_import(db,key)
    assert before['scene_ids']==[second] and before['original_ids']==[]
    personal.save('favorite',first,{'favorite':False},document_id=first,expected_revision=1)
    personal.save('favorite',second,{'favorite':True},document_id=second)
    after=undo_import(db,key)
    assert after['archived_scenes']==before['archived_scenes']==1 and after['scene_ids']==[first]
    with pytest.raises(ValueError,match='重新查看撤销范围'):
        undo_import(db,key,expected=before)
    with Store(db,read_only=True) as store:
        assert store.read(first)['lifecycle']==store.read(second)['lifecycle']=='active'
    undo_import(db,key,expected=after)
    with Store(db,read_only=True) as store:
        assert store.read(first)['lifecycle']=='archived' and store.read(second)['lifecycle']=='active'


def test_undo_cannot_detach_a_queued_file_or_an_agent_handoff(settings):
    from serein.imports import undo_import
    from serein.work_tasks import execute, status, work
    db=settings.database
    client=TestClient(create_app(settings,token='synthetic',live=True),headers={'Authorization':'Bearer synthetic'})
    files=[]
    for name in ('first','second'):
        key=stage(db,json.dumps({**messages(),'id':name}),name+'.json','auto',False)['id']
        advance_import(settings,key)
        preview=undo_import(db,key)
        files.append((key,preview))
        client.post('/v1/imports/'+key+'/summarize',json={}).raise_for_status()
    for key,preview in files:
        with pytest.raises(ValueError,match='排队或整理'):
            undo_import(db,key,expected=preview)
    for key,_ in files:
        queued=status(db,'pipeline')
        result=asyncio.run(execute(db,'pipeline',lambda:work(settings,'pipeline',queued['arguments']),queued_id=queued['run_id']))
        assert result['upload_id']==key and result['status']=='awaiting_agent'
    for key,preview in files:
        with pytest.raises(ValueError,match='单文件摘要'):
            undo_import(db,key)
        with pytest.raises(ValueError,match='单文件摘要'):
            undo_import(db,key,expected=preview)
    with Store(db,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM file_imports').fetchone()[0]==2
        assert store.conn.execute('SELECT count(*) FROM raw_events').fetchone()[0]==4


def test_undo_after_pausing_file_summary_clears_note_and_rejects_late_enqueue(settings):
    from serein.imports import undo_import
    from serein.work_tasks import enqueue, pause
    db=settings.database
    key=stage(db,json.dumps(messages()),'first.json','auto',False)['id']
    advance_import(settings,key)
    client=TestClient(create_app(settings,token='synthetic',live=True),headers={'Authorization':'Bearer synthetic'})
    task=client.post('/v1/imports/'+key+'/summarize',json={}).json()['task']
    pause(db,'pipeline')
    undo_import(db,key,expected=undo_import(db,key))
    with pytest.raises(ValueError,match='撤销'):
        enqueue(db,'pipeline',task['arguments'])
    with Store(db,read_only=True) as store:
        assert not store.conn.execute('SELECT * FROM background_state WHERE name=?',('summary:'+key,)).fetchone()
        assert not store.conn.execute('SELECT * FROM raw_events').fetchone()


def test_disconnected_inspection_cancels_parser(settings,monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from serein.api.imports import routes,to_process
    async def check():
        started=asyncio.Event()
        stopped=asyncio.Event()
        async def parse(*args,cancellable):
            assert cancellable
            started.set()
            try:await asyncio.Event().wait()
            finally:stopped.set()
        async def disconnected():return started.is_set()
        monkeypatch.setattr(to_process,'run_sync',parse)
        endpoint=next(r.endpoint for r in routes(settings,[]).routes if r.path=='/v1/imports/inspect')
        with pytest.raises(HTTPException) as error:
            await asyncio.wait_for(endpoint(SimpleNamespace(content='{}',filename='big.json',mode='auto',tagging=False),
                                           SimpleNamespace(is_disconnected=disconnected)),2)
        assert error.value.status_code==499 and stopped.is_set()
    asyncio.run(check())


@pytest.mark.parametrize('duplicate_tagging',[None,False,True])
def test_undo_cancels_unstarted_tagging_unless_new_owner_opted_in(settings,monkeypatch,duplicate_tagging):
    from serein.core.personal import Personal
    from serein.imports import undo_import
    from serein.import_tagging import tag_one
    db=settings.database
    data=operit()
    data['memories']+=operit('second','other')['memories']
    key=stage(db,json.dumps(data),'two.json','operit',True)['id']
    advance_import(settings,key,batch_size=1)
    save_settings(db,{'models':[{'id':'test','model':'test','base_url':'https://synthetic.invalid'}],
                      'assignments':{'operit_tagging':'test'}})
    calls=[]
    async def complete(*args):
        calls.append(True)
        return {'choices':[{'message':{'content':'{"domain":null,"entities":[],"cues":["original"]}'}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)
    asyncio.run(process(db))
    assert not calls
    with Store(db,read_only=True) as store:
        job=dict(store.conn.execute('SELECT * FROM import_tag_jobs').fetchone())
    doc_id=job['document_id']
    if duplicate_tagging is None:
        Personal(db).save('favorite',doc_id,{'favorite':True},document_id=doc_id)
    else:
        other=stage(db,json.dumps(operit()),'duplicate.json','operit',duplicate_tagging)['id']
        assert advance_import(settings,other)['duplicate']==1
    preview=undo_import(db,key)
    assert preview['kept']==1 and preview['remaining']==1
    undo_import(db,key,expected=preview)
    asyncio.run(tag_one(db,job))  # A worker still has the original job snapshot.
    assert not calls
    asyncio.run(process(db))
    assert len(calls)==int(bool(duplicate_tagging))
    with Store(db,read_only=True) as store:
        assert store.read(doc_id)['lifecycle']=='active'
        current=store.conn.execute('SELECT upload_id,status FROM import_tag_jobs').fetchone()
        if duplicate_tagging:assert tuple(current)==(other,'done')
        else:assert not current


def test_undo_discards_inflight_tagging_on_a_kept_scene(settings,monkeypatch):
    from serein.core.personal import Personal
    from serein.imports import undo_import
    db=settings.database
    key=stage(db,json.dumps(operit()),'protected.json','auto',True)['id']
    advance_import(settings,key)
    doc_id=undo_import(db,key)['scene_ids'][0]
    Personal(db).save('favorite',doc_id,{'favorite':True},document_id=doc_id)
    save_settings(db,{'models':[{'id':'test','model':'test','base_url':'https://synthetic.invalid'}],
                      'assignments':{'operit_tagging':'test'}})
    async def late_reply(*args):
        undo_import(db,key,expected=undo_import(db,key))
        return {'choices':[{'message':{'content':'{"domain":null,"entities":[],"cues":["late"]}'}}]}
    monkeypatch.setattr('serein.model_runtime.complete',late_reply)
    asyncio.run(process(db))
    with Store(db,read_only=True) as store:
        assert not store.conn.execute('SELECT * FROM import_tag_jobs').fetchone()
        assert store.read(doc_id)['revision']==1 and store.read(doc_id)['metadata']['scene_cues']==[]


def test_old_tagging_reply_does_not_finish_new_import(settings,monkeypatch):
    from serein.imports import undo_import
    content=json.dumps(operit())
    key=stage(settings.database,content,'again.json','auto',True)['id']
    advance_import(settings,key)
    save_settings(settings.database,{'models':[{'id':'test','model':'test','base_url':'https://synthetic.invalid'}],
                                     'assignments':{'operit_tagging':'test'}})
    async def late_reply(*args):
        undo_import(settings.database,key,expected=undo_import(settings.database,key))
        stage(settings.database,content,'again.json','auto',True)
        advance_import(settings,key)
        return {'choices':[{'message':{'content':'{"domain":null,"entities":[],"cues":["old cue"]}'}}]}
    monkeypatch.setattr('serein.model_runtime.complete',late_reply)
    asyncio.run(process(settings.database))
    with Store(settings.database) as store:
        job=store.conn.execute('SELECT document_id,status,attempts FROM import_tag_jobs').fetchone()
        assert (job['status'],job['attempts'])==('pending',0)
        assert store.read(job['document_id'])['metadata']['scene_cues']==[]


def router_texts(task):
    block=task['request']['prompt'].split('<raw_messages_json>\n',1)[1]
    rows,_=json.JSONDecoder().raw_decode(block)
    return [row['text'] for row in rows]


@pytest.mark.parametrize('wrapper',['messages','events'])
def test_table_export_preserves_row_session_and_reused_message_ids(settings,wrapper):
    rows=[{'id':i,'session_id':session,'role':role,'content':f'{session} {role}'}
          for i,role in [(0,'user'),(1,'assistant')] for session in [0,'file']]
    data={wrapper:rows}
    task=stage(settings.database,json.dumps(data),'export.json','conversation',False)
    result=advance_import(settings,task['id'])
    assert (result['sessions'],result['inserted'],result['failed'])==(2,4,0)
    second=stage(settings.database,json.dumps({wrapper:list(reversed(rows))}),'again.json','conversation',False)
    assert advance_import(settings,second['id'])['duplicate']==4
    with Store(settings.database,read_only=True) as store:
        saved=store.conn.execute('SELECT session_id,role,text,metadata_json FROM raw_events ORDER BY id').fetchall()
    assert [(r['session_id'],r['role'],r['text']) for r in saved]==[(str(r['session_id']),r['role'],r['content']) for r in rows]
    assert [json.loads(r['metadata_json'])['original_message_id'] for r in saved]==['0','0','1','1']


def test_jsonl_error_locates_the_file_line_including_blank_lines():
    with pytest.raises(ValueError,match='JSONL 第 4 行、第 2 列'):
        parse_file('\ufeff\n{"role":"user","content":"one"}\n\n{bad','export.jsonl',NAMES)

def test_chatgpt_current_branch_and_claude_sessions():
    nodes={key:{'parent':parent,'message':{'id':key,'author':{'role':role},'content':{'parts':[body]},'create_time':1700000000}}
           for key,parent,role,body in [('u',None,'user','Question'),('old','u','assistant','Unselected'),('new','u','assistant','Selected')]}
    parsed=parse_file(json.dumps({'id':'thread','mapping':nodes,'current_node':'new'}),'chat.json',NAMES)
    assert [row['text'] for row in parsed['entries']]==['Question','Selected']
    with pytest.raises(ValueError,match='current_node'):
        parse_file(json.dumps({'mapping':nodes}),'chat.json',NAMES)
    claude=[{'uuid':f'c{i}','chat_messages':[{'uuid':'reused','sender':'human','text':f'conversation {i}',
        'created_at':'2025-01-01T00:00:00Z'}]} for i in range(2)]
    parsed=parse_file(json.dumps(claude),'claude.json',NAMES)
    assert len({item['session_id'] for item in parsed['entries']})==2
    assert len({item['source_event_id'] for item in parsed['entries']})==2

def test_generic_jsonl_markdown_and_invalid_json():
    parsed=parse_file('\n'.join(json.dumps(row) for row in messages()['messages']),'chat.jsonl',NAMES)
    assert len(parsed['entries'])==2
    parsed=parse_file('Nori: hello\nAtlas: welcome\n```\nuser: quoted code\n```','chat.md',NAMES)
    assert [row['role'] for row in parsed['entries']]==['user','assistant']
    assert 'user: quoted code' in parsed['entries'][1]['text']
    with pytest.raises(ValueError,match='JSON 格式'):
        parse_file('{broken','chat.json',NAMES)
    with pytest.raises(ValueError,match='无法识别'):
        parse_file('{"secret":"not a transcript"}','chat.json',NAMES)


def aru_export(*turns):
    header='# 观测日志\n\n> 由 Aru 导出于: 2026-06-10T18:00:00Z\n\n'
    return header+''.join(f'\n---\n\n## {speaker} · {sent}\n\n{body}\n' for speaker,sent,body in turns)


def test_aru_markdown_preserves_dated_roles_and_nested_markdown():
    body='  初始缩进  \n\n---\n\n## 里程碑 · 进度\n用户：这仍是正文\n```md\n---\n\n## 你 · 2026-05-01T11:00:00Z\n```'
    content=aru_export(('你','2026-06-01T12:30:00Z',body),('白鹭 · 测试','2026-06-01T20:30:02.012+08:00','🌧️ 保留尾空格  '))
    data=parse_file('\ufeff'+content.replace('\n','\r\n'),'conversation.md',NAMES)
    assert data['format']=='aru'
    a,b=data['entries']
    assert [(e['role'],e['text']) for e in (a,b)]==[('user',body),('assistant','🌧️ 保留尾空格  ')]
    assert a['created_at']=='2026-06-01T12:30:00+00:00'
    assert b['created_at']=='2026-06-01T20:30:02.012000+08:00'
    assert b['metadata']['conversation_title']=='观测日志'
    assert b['metadata']['original_message']['speaker']=='白鹭 · 测试'
    assert b['metadata']['original_timestamp']=='2026-06-01T20:30:02.012+08:00'
    assert a['session_id']==b['session_id'] and a['source']=='import-aru'


def test_aru_marker_required_and_damaged_exports_do_not_become_one_user_message():
    content=aru_export(('你','2026-05-01T11:00:00Z','问题'),('白鹭','2026-02-30T12:00:00Z','回答'))
    with pytest.raises(ValueError,match='Aru 第 2 条'):
        parse_file(content,'conversation.md',NAMES)
    with pytest.raises(ValueError,match='Aru'):
        parse_file(aru_export()+'正文','conversation.md',NAMES)
    with pytest.raises(ValueError,match='多份 Aru'):
        parse_file(aru_export()+content,'conversation.md',NAMES)
    plain=parse_file(content.replace('由 Aru 导出于','其他记录'),'conversation.md',NAMES)
    assert plain['format']=='text' and plain['entries'][0]['text'].startswith('# 观测日志')


def test_aru_preview_archive_and_reexport_without_duplicate_originals(settings):
    sent='2026-06-01T10:30:00Z'
    content=aru_export(('你',sent,'问题一'),('你',sent,'补充'),('系统',sent,'过滤'),('白鹭',sent,'回答'),('你',sent,''))
    preview=stage(settings.database,content,'conversation.md','auto',True)
    assert (preview['format'],preview['sessions'],preview['total'])==('aru',1,3)
    assert [e['role'] for e in preview['preview']]==['user','user','assistant']
    assert not preview['tagging'] and any('2 条系统' in warning for warning in preview['warnings'])
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_events').fetchone()[0]==0
    assert advance_import(settings,preview['id'])['inserted']==3
    other=stage(settings.database,content.replace('18:00:00','19:00:00'),'again.md','conversation',False)
    assert advance_import(settings,other['id'])['duplicate']==3
    with Store(settings.database,read_only=True) as store:
        rows=store.conn.execute("SELECT text FROM raw_events WHERE source='import-aru' ORDER BY id").fetchall()
        assert [row['text'] for row in rows]==['问题一','补充','回答']
    assert asyncio.run(advance(settings.database,include_recent=True))['status']=='current'


@pytest.mark.parametrize('data', [
    {'mapping':{'root':None},'current_node':'root'},
    {'mapping':{'root':{'message':'invalid'}},'current_node':'root'},
    {'messages':[{'role':'user','content':'hello','timestamp':10**50}]},
])
def test_preview_reports_invalid_export_without_staging(settings, data):
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    result=client.post('/v1/imports/preview',json={'filename':'chat.json','content':json.dumps(data)})
    assert result.status_code == 400
    assert client.get('/v1/imports').json()['items'] == []


def test_markdown_preserves_bold_body_and_nested_fence_examples():
    transcript = "\n".join(["**Nori:** **keep this**", "Atlas: **also bold**", "````md",
                            "```", "user: an example", "```", "~~~", "````", "**Nori**: done"])
    entries = parse_file(transcript, 'chat.md', NAMES)['entries']
    assert [(r['role'],r['text']) for r in entries] == [
        ('user','**keep this**'),
        ('assistant','**also bold**\n````md\n```\nuser: an example\n```\n~~~\n````'),
        ('user','done')]


def sillytavern(count=6,integrity='synthetic-chat'):
    header={'user_name':'Sample User','character_name':'Sample Assistant',
            'chat_metadata':{'integrity':integrity,'variables':{'synthetic':'value'}}}
    rows=[{'name':'Sample User' if i%2==0 else 'Sample Assistant','is_user':i%2==0,
           'is_system':i<4,'mes':f'  Synthetic message {i}\n',
           'send_date':f'2025-01-01T12:{i:02d}:00.000Z','extra':{'reasoning':'Not dialogue'}} for i in range(count)]
    rows[3].update(swipes=[rows[3]['mes'],'Unselected reply'],swipe_id=0,
                   continueHistory=[{'mes':'Old continuation'}],continueSwipe={'mes':'Continuation state'})
    return header,rows


def jsonl(header,rows):
    return '\n'.join(json.dumps(row,ensure_ascii=False) for row in [header,*rows])


def test_sillytavern_hidden_dialogue_current_text_and_original_metadata():
    header,rows=sillytavern()
    parsed=parse_file('\ufeff'+jsonl(header,rows),'chat.jsonl',NAMES)
    assert parsed['format']=='sillytavern' and len(parsed['entries'])==6
    assert [row['text'] for row in parsed['entries']]==[row['mes'] for row in rows]
    assert [row['role'] for row in parsed['entries']]==['user','assistant']*3
    assert parsed['sillytavern_header']==header
    assert len({row['session_id'] for row in parsed['entries']})==1
    for entry,original in zip(parsed['entries'],rows):
        assert entry['source']=='import-sillytavern'
        assert entry['metadata']['original_message']==original
        assert entry['metadata']['original_timestamp']==original['send_date']
        assert entry['metadata']['timestamp_source']=='export'
    assert parsed['entries'][3]['created_at']=='2025-01-01T12:03:00+00:00'
    assert any('4 条 SillyTavern 隐藏消息' in warning for warning in parsed['warnings'])


def test_sillytavern_segment_overlap_append_conflict_and_session_boundaries(settings):
    header,rows=sillytavern(8)
    def imported(header,rows,name):
        preview=stage(settings.database,jsonl(header,rows),name,'conversation',False)
        return advance_import(settings,preview['id'])
    first=imported(header,rows[:4],'first.jsonl')
    assert first['inserted']==4
    second=imported(header,rows[2:],'second.jsonl')
    assert second['inserted']==4 and second['duplicate']==2
    changed_header={**header,'chat_metadata':{**header['chat_metadata'],'variables':{'changed':'metadata'}}}
    repeated=imported(changed_header,rows,'renamed.jsonl')
    assert repeated['duplicate']==8 and repeated['inserted']==0
    changed=[*rows];changed[3]={**rows[3],'mes':'Edited chosen reply'}
    conflict=imported(header,changed,'edited.jsonl')
    assert conflict['failed']==1 and conflict['duplicate']==7 and conflict['inserted']==0
    other_header={**header,'chat_metadata':{'integrity':'other-chat'}}
    assert imported(other_header,rows[:4],'other.jsonl')['inserted']==4
    with Store(settings.database) as store:
        originals=store.conn.execute("SELECT * FROM raw_events WHERE source='import-sillytavern' ORDER BY id").fetchall()
        assert [row['text'] for row in originals[:8]]==[row['mes'] for row in rows]
        assert len({row['session_id'] for row in originals})==2
        assert json.loads(originals[3]['metadata_json'])['original_message']==rows[3]
        assert json.loads(store.conn.execute('SELECT payload_json FROM file_imports WHERE id=?',(first['id'],)).fetchone()[0])['sillytavern_header']==header
        assert store.conn.execute('SELECT count(*) FROM documents').fetchone()[0]==0
    assert asyncio.run(advance(settings.database,include_recent=True))['status']=='current'


def test_sillytavern_preview_batch_resume_and_explicit_summary(settings):
    from serein.imports import release_imported_originals
    header,rows=sillytavern(28)
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    response=client.post('/v1/imports/preview',json={'filename':'tavern.jsonl','content':jsonl(header,rows)})
    assert response.status_code==200,response.text
    preview=response.json();assert preview['format']=='sillytavern' and preview['sessions']==1 and preview['total']==28
    with Store(settings.database) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_events').fetchone()[0]==0
    assert advance_import(settings,preview['id'])['processed']==25
    assert asyncio.run(advance(settings.database,include_recent=True))['status']=='current'
    result=advance_import(settings,preview['id'])
    assert result['processed']==28 and result['inserted']==28 and result['failed']==0
    assert asyncio.run(advance(settings.database,include_recent=True))['status']=='current'
    release_imported_originals(settings.database,preview['id'])
    task=asyncio.run(advance(settings.database,include_recent=True))
    assert task['role']=='track_router'
    assert router_texts(task)==[row['mes'] for row in rows]


def test_sillytavern_legacy_header_missing_dates_and_timestamp_collisions():
    header,rows=sillytavern()
    header['chat_metadata'].pop('integrity');header['create_date']='synthetic-create-date'
    parsed=parse_file(jsonl(header,rows),'legacy.jsonl',NAMES)
    cropped=parse_file(jsonl(header,rows[2:]),'cropped.jsonl',NAMES)
    assert parsed['entries'][2]['source_event_id']==cropped['entries'][0]['source_event_id']
    header.pop('create_date')
    unknown=parse_file(jsonl(header,rows),'unknown.jsonl',NAMES)
    assert any('缺少 integrity / create_date' in warning for warning in unknown['warnings'])
    rows[0].pop('send_date');rows[2]['send_date']=rows[4]['send_date']
    parsed=parse_file(jsonl(header,rows),'missing.jsonl',NAMES,stamp='2026-10-02T00:00:00+00:00')
    assert parsed['entries'][0]['metadata']['timestamp_source']=='import_time'
    assert parsed['entries'][0]['created_at']=='2026-10-02T00:00:00+00:00'
    assert len({row['source_event_id'] for row in parsed['entries']})==6
    assert any('同一段' in warning for warning in parsed['warnings'])
    assert any('按会话内位置识别' in warning for warning in parsed['warnings'])


@pytest.mark.parametrize('invalid',[{'is_user':'false'},{'mes':[]},{'send_date':'not-a-date'}])
def test_sillytavern_invalid_message_rejected_before_import(settings,invalid):
    header,rows=sillytavern();rows[1].update(invalid)
    with pytest.raises(ValueError):stage(settings.database,jsonl(header,rows),'invalid.jsonl','auto',False)
    with Store(settings.database) as store:
        assert store.conn.execute('SELECT count(*) FROM file_imports').fetchone()[0]==0
        assert store.conn.execute('SELECT count(*) FROM raw_events').fetchone()[0]==0

def test_upload_preview_resume_and_no_processing_partial_file(settings):
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    body=json.dumps(messages(28))
    preview=client.post('/v1/imports/preview',json={'filename':'chat.json','content':body}).json()
    assert preview['total']==28 and preview['processed']==0
    with Store(settings.database) as store:assert store.conn.execute('SELECT COUNT(*) FROM raw_events').fetchone()[0]==0
    queued=client.post('/v1/imports/'+preview['id']+'/continue').json()
    assert queued['status']=='queued'
    assert client.post('/v1/imports/'+preview['id']+'/continue').json()['run_id']==queued['run_id']
    part=advance_import(settings,preview['id'])
    assert part['processed']==25
    assert asyncio.run(advance(settings.database,include_recent=True))['status']=='current'
    other=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    assert other.get('/v1/imports').json()['items'][0]['processed']==25
    assert other.post('/v1/imports/'+preview['id']+'/continue').json()['run_id']==queued['run_id']
    from serein.work_tasks import execute, work
    result=asyncio.run(execute(settings.database,queued['id'],lambda:work(settings,queued['id'],{}),queued_id=queued['run_id']))
    assert result['inserted']==28 and result['status']=='completed'
    assert asyncio.run(advance(settings.database,include_recent=True))['status']=='current'
    same=stage(settings.database,body,'renamed.json','auto',True)
    assert same['id']==preview['id'] and same['inserted']==28
    with Store(settings.database) as store:
        assert store.conn.execute('SELECT text FROM raw_events ORDER BY id LIMIT 1').fetchone()[0]=='  original 0\n'
    client.headers.clear();assert client.get('/v1/imports').status_code==401

def operit(body='\nOriginal body.\n',uuid='stable-uuid'):
    return {'exportDate':1700000000000,'memories':[{'uuid':uuid,'title':'Original title','content':body,
        'contentType':'text/plain','createdAt':1700000000000,'updatedAt':1700000001000,
        'tagNames':['original tag'],'folderPath':'Books','importance':.9}], 'links':[{'source':uuid,'target':'other'}]}


def test_first_import_stores_passages_without_models_and_duplicate_reuses_them(settings,monkeypatch):
    import sqlite3
    from serein.recall.passage_layouts import layout_path
    save_settings(settings.database,{'recall':{'passages_enabled':True}})
    data=operit('原文。'*200)
    preview=stage(settings.database,json.dumps(data),'long.json','operit',False)
    assert advance_import(settings,preview['id'])['inserted']==1
    with sqlite3.connect(layout_path(settings.database)) as db:
        row=db.execute('SELECT * FROM layouts').fetchone()
        assert row[2]==500 and len(json.loads(row[3]))>1
    monkeypatch.setattr('serein.recall.passages.slices',lambda *a,**kw:pytest.fail('Repeated import cut existing memory'))
    data['exportDate']+=1
    again=stage(settings.database,json.dumps(data),'again.json','operit',False)
    assert advance_import(settings,again['id'])['duplicate']==1

def test_operit_originals_metadata_duplicates_and_conflict(settings):
    data=operit();preview=stage(settings.database,json.dumps(data),'operit.json','operit',True)
    result=advance_import(settings,preview['id']);assert result['inserted']==1
    with Store(settings.database) as store:
        key=store.conn.execute("SELECT id FROM documents WHERE kind='scene'").fetchone()[0]
        doc=store.read(key)
        assert doc['body_md']=='\nOriginal body.\n'
        assert doc['metadata']['operit_original']['folderPath']=='Books'
        assert doc['metadata']['date']=='2023-11-15'  # Preserve the old import's UTC+8 calendar date.
        assert doc['metadata']['scene_cues']==[]
        assert store.conn.execute('SELECT COUNT(*) FROM raw_events').fetchone()[0]==0
        assert store.conn.execute('SELECT COUNT(*) FROM index_outbox').fetchone()[0]>0
        assert store.conn.execute('SELECT COUNT(*) FROM scene_relations').fetchone()[0]==0
    data['exportDate']+=1
    again=stage(settings.database,json.dumps(data),'second.json','auto',True)
    assert advance_import(settings,again['id'])['duplicate']==1
    data['memories'][0]['content']='conflicting body'
    changed=stage(settings.database,json.dumps(data),'changed.json','auto',True)
    result=advance_import(settings,changed['id']);assert result['failed']==1
    with Store(settings.database) as store:assert store.read(key)['body_md']=='\nOriginal body.\n'

def test_operit_tagging_waits_for_model_and_never_rewrites_body(settings,monkeypatch):
    preview=stage(settings.database,json.dumps(operit()),'operit.json','auto',True)
    advance_import(settings,preview['id'])
    asyncio.run(process(settings.database))
    with Store(settings.database) as store:assert store.conn.execute('SELECT status FROM import_tag_jobs').fetchone()[0]=='pending'
    save_settings(settings.database,{'models':[{'id':'local','model':'deepseek-flash','base_url':'https://api.deepseek.com'}],
        'assignments':{'operit_tagging':'local'},'identity':NAMES})
    async def complete(model,payload):
        request=json.loads(payload['messages'][1]['content']);assert request['identity']['ai_name']=='Atlas'
        assert '额外返回 cues 数组' in payload['messages'][0]['content']
        assert 'Atlas' in request['forbidden_names']
        assert payload['thinking']=={'type':'disabled'}
        return {'choices':[{'message':{'content':json.dumps({'entities':[],'cues':['Original body'],'tags':['reading'],'domain':'life','body':'Invented text ignored'})}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)
    asyncio.run(process(settings.database))
    with Store(settings.database) as store:
        key=store.conn.execute('SELECT document_id FROM import_tag_jobs').fetchone()[0]
        assert store.conn.execute('SELECT status FROM import_tag_jobs').fetchone()[0]=='done'
        doc=store.read(key);assert doc['body_md']=='\nOriginal body.\n' and 'tags' not in doc['metadata']
        assert doc['metadata']['canonical_domain']=='life'
        assert doc['metadata']['operit_original']['tagNames']==['original tag'] and doc['metadata']['scene_cues']==['Original body']
        assert doc['metadata']['operit_cues_generated'] is True
        from serein.recall.scene import cue_matches
        from serein.recall.query import Query
        assert cue_matches(doc,Query('Original body'))
    from serein.imports import undo_import
    assert undo_import(settings.database,preview['id'])['archived_scenes']==1


def test_custom_tagging_domains_persist_and_drive_boundaries(settings):
    from serein.deployment import read_settings
    from serein.recall.service import Recall
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    before=client.get('/v1/settings').json()
    assert len(before['tagging']['domains'])==7
    custom={'key':'reading','label':'阅读','description':'阅读经历','policy':'excluded'}
    result=client.patch('/v1/settings',json={'tagging':{'domains':[custom]}})
    assert result.status_code==200,result.text
    assert read_settings(settings.database)['tagging']['domains']==[custom]
    assert Recall(settings).policy.domains['reading']=='excluded'
    published=client.get('/api/semantic-recall/domain-policies').json()
    assert published['policies']==[custom]
    assert client.post('/api/semantic-recall/domain-policies/publish',json={
        'confirm':'PUBLISH_DOMAIN_RECALL_POLICIES','expected_dataset_version':published['dataset_version'],
        'policies':[{'key':'reading','policy':'normal'}]}).status_code==200
    assert Recall(settings).policy.domains['reading']=='normal'
    assert client.patch('/v1/settings',json={'tagging':{'domains':[custom,custom]}}).status_code==422


def test_domain_editor_updates_next_tagging_request_without_restart(settings, monkeypatch):
    from serein.compat.scenes import Scenes
    from serein.deployment import read_settings
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    save_settings(settings.database,{'models':[{'id':'tagger','model':'synthetic','base_url':'http://127.0.0.1:9/v1'}],
        'assignments':{'operit_tagging':'tagger'}})
    endpoint='/api/semantic-recall/domain-policies'
    baseline=client.get(endpoint).json()
    custom={'key':'reading','label':'阅读','description':'书籍与阅读经历，不包含项目文档','policy':'normal'}
    scenes=Scenes(settings.database)
    scenes.write('A book borrowed on Sunday.',['Sunday book'],title='Pending before domain change')
    calls=[]
    async def complete(model,payload):
        calls.append(json.loads(payload['messages'][1]['content']))
        return {'choices':[{'message':{'content':'{"domain":"reading","entities":[]}'}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)

    def publish(domains,version):
        return client.post(endpoint+'/publish',json={'confirm':'PUBLISH_DOMAIN_RECALL_POLICIES',
            'expected_dataset_version':version,'domains':domains})

    catalog=[*baseline['policies'],custom]
    def semantic_catalog():
        # The tagger sees domain meanings; surfacing policies belong to the host.
        return [{key:item[key] for key in ('key','label','description')} for item in catalog]
    added=publish(catalog,baseline['dataset_version'])
    assert added.status_code==200,added.text
    assert client.get(endpoint).json()['policies']==catalog
    asyncio.run(process(settings.database))
    assert calls[-1]['domains']==semantic_catalog()
    updated={**custom,'label':'阅读与书评','description':'阅读体验、书评与借阅；排除工作文档'}
    catalog[-1]=updated
    changed=publish(catalog,added.json()['dataset_version'])
    assert changed.status_code==200,changed.text
    assert publish(catalog,baseline['dataset_version']).status_code==409
    assert publish([updated,updated],changed.json()['dataset_version']).status_code==400
    scenes.write('Another reading experience.',['another book'],title='After description update')
    asyncio.run(process(settings.database))
    assert len(calls)==2  # Existing tagged memories are not tagged again.
    assert calls[-1]['domains']==semantic_catalog()
    assert read_settings(settings.database)['tagging']['domains']==catalog
    assert publish(baseline['policies'],changed.json()['dataset_version']).status_code==200
    assert client.get(endpoint).json()['policies']==baseline['policies']


def test_selected_tagging_binds_existing_cue_to_exact_passage(settings,monkeypatch):
    from serein.recall.legacy_indexes import cue_index
    save_settings(settings.database,{'models':[{'id':'tagger','model':'deepseek-flash','base_url':'https://api.deepseek.com/anthropic','protocol':'anthropic'}],
        'assignments':{'operit_tagging':'tagger'}})
    seen=[]
    async def complete(model,payload):
        assert payload['reasoning']=={'effort':'none'}
        seen.append((model,payload))
        return {'choices':[{'message':{'content':json.dumps({'bindings':[
            {'cue':'借书','passage_ordinal':0,'evidence':'借了一本书','confidence':.9},
            {'cue':'旅行','passage_ordinal':None,'evidence':'','confidence':0}]},ensure_ascii=False)}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)
    index=cue_index(settings,profile={'model':'synthetic-embedding','document_instruction':''})
    passages=[{'ordinal':0,'start_offset':0,'end_offset':9,'text':'今天借了一本书。'}]
    output=asyncio.run(index.binder.bind(title='图书馆',cues=['借书','旅行'],passages=passages))
    valid,invalid=index._validated_bindings(output,cues=['借书','旅行'],passages=passages)
    assert seen[0][0]['id']=='tagger' and seen[0][0]['protocol']=='anthropic'
    assert 'one exact continuous substring' in seen[0][1]['messages'][0]['content']
    assert len(valid)==1 and valid[0]['evidence_text']=='借了一本书'
    output['bindings'][0]['evidence']='虚构证据'
    valid,invalid=index._validated_bindings(output,cues=['借书','旅行'],passages=passages)
    assert not valid and invalid


def test_tagging_regular_scene_preserves_authored_cues_and_domain(settings,monkeypatch):
    from serein.compat.scenes import Scenes
    scenes=Scenes(settings.database)
    scenes.write('A book borrowed on Sunday.',['Sunday book'],title='New reading')
    scenes.write('A user classified memory.',['authored cue'],title='Already classified',domain='inner')
    save_settings(settings.database,{'models':[{'id':'tagger','model':'synthetic','base_url':'http://127.0.0.1:9/v1'}],
        'assignments':{'operit_tagging':'tagger'},'tagging':{'domains':[
            {'key':'reading','label':'阅读','description':'书籍与阅读经历','policy':'normal'}]}})
    calls=[]
    async def complete(model,payload):
        request=json.loads(payload['messages'][1]['content']);calls.append(request)
        assert [item['key'] for item in request['domains']]==['reading']
        return {'choices':[{'message':{'content':'{"domain":"reading","entities":[],"tags":["invented small tag"]}'}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)
    asyncio.run(process(settings.database))
    asyncio.run(process(settings.database))
    assert len(calls)==2
    with Store(settings.database) as store:
        docs={store.read(row[0])['title']:store.read(row[0]) for row in store.conn.execute("SELECT id FROM documents WHERE kind='scene'")}
    assert docs['New reading']['metadata']['canonical_domain']=='reading'
    assert docs['New reading']['metadata']['scene_cues']==['Sunday book']
    assert 'tags' not in docs['New reading']['metadata']
    assert docs['Already classified']['metadata']['canonical_domain']=='inner'

def test_conflicting_chat_message_and_unknown_timestamps_are_not_overwritten(settings):
    data=messages();data['messages'][0].pop('timestamp')
    first=stage(settings.database,json.dumps(data),'first.json','auto',False);advance_import(settings,first['id'])
    data['messages'].append({'id':'m2','role':'user','content':'new message'})
    second=stage(settings.database,json.dumps(data),'second.json','auto',False)
    result=advance_import(settings,second['id']);assert result['duplicate']==2 and result['inserted']==1
    data['messages'][0]['content']='changed original'
    third=stage(settings.database,json.dumps(data),'third.json','auto',False)
    assert advance_import(settings,third['id'])['failed']==1

@pytest.mark.parametrize('cues',[[],['Original body']])
def test_operit_completed_tagging_backfills_cues_once_and_respects_opt_out(settings,monkeypatch,cues):
    from serein.tagging_entities import snapshot,VERSION
    data=operit()
    upload=stage(settings.database,json.dumps(data),'old-operit.json','auto',True)
    advance_import(settings,upload['id'])
    with Store(settings.database) as store:
        key=store.conn.execute('SELECT document_id FROM import_tag_jobs').fetchone()[0]
        doc=store.read(key);_,stamp=snapshot(store,doc)
        store.revise(key,expected_revision=doc['revision'],title=doc['title'],body_md=doc['body_md'],
            metadata={**doc['metadata'],'entity_extraction_version':VERSION,'entity_input_hash':stamp,'tagged_entities':[],
                      'canonical_domain':'inner','operit_tagging_status':'done'})
        store.conn.execute("UPDATE import_tag_jobs SET body_hash=?,status='done'",(stamp,))
    data['memories'][0]['uuid']='opted-out'
    skipped=stage(settings.database,json.dumps(data),'opted-out.json','auto',False)
    advance_import(settings,skipped['id'])
    save_settings(settings.database,{'models':[{'id':'local','model':'synthetic','base_url':'http://127.0.0.1:9/v1'}],
        'assignments':{'operit_tagging':'local'}})
    calls=[]
    async def complete(model,payload):
        calls.append(payload)
        return {'choices':[{'message':{'content':json.dumps({'domain':'life','entities':[],'cues':cues})}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)
    for _ in range(3):asyncio.run(process(settings.database))
    assert len(calls)==1
    with Store(settings.database) as store:
        doc=store.read(key)
        assert doc['metadata']['scene_cues']==cues and doc['metadata']['operit_cues_generated'] is True
        assert doc['metadata']['canonical_domain']=='inner' and doc['body_md']=='\nOriginal body.\n'
        assert store.conn.execute('SELECT count(*) FROM import_tag_jobs').fetchone()[0]==1


def test_operit_named_cue_is_dropped_without_retry(settings,monkeypatch):
    upload=stage(settings.database,json.dumps(operit()),'operit.json','auto',True)
    advance_import(settings,upload['id'])
    save_settings(settings.database,{'models':[{'id':'local','model':'synthetic','base_url':'http://127.0.0.1:9/v1'}],
        'assignments':{'operit_tagging':'local'},'identity':NAMES})
    calls=[]
    async def complete(model,payload):
        request=json.loads(payload['messages'][1]['content']);calls.append(request)
        return {'choices':[{'message':{'content':json.dumps({'domain':'life','entities':[],'cues':['Atlas remembers this']})}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)
    asyncio.run(process(settings.database))
    with Store(settings.database) as store:
        row=store.conn.execute('SELECT * FROM import_tag_jobs').fetchone()
        assert row['status']=='done' and row['attempts']==1 and row['error']==''
        assert store.read(row['document_id'])['metadata']['scene_cues']==[]
        assert store.read(row['document_id'])['metadata']['operit_cues_generated'] is True
    asyncio.run(process(settings.database));assert len(calls)==1


def test_retry_one_preserves_success_and_other_failures(settings):
    from serein.imports import initialize_imports
    from serein.api.imports import routes
    from fastapi import FastAPI
    initialize_imports(settings.database)
    with Store(settings.database) as store:
        for key,state in [('a','failed'),('b','failed'),('c','done')]:
            store.conn.execute("INSERT INTO import_tag_jobs(document_id,body_hash,upload_id,status,attempts,error) VALUES (?,?,'',?,3,'prior reason')",(key,'hash',state))
    app=FastAPI();app.include_router(routes(settings,[]))
    client=TestClient(app)
    assert client.post('/v1/imports/retry-tagging',json={'limit':1}).json()=={'queued':1}
    with Store(settings.database) as store:
        rows=store.conn.execute('SELECT document_id,status,attempts,error FROM import_tag_jobs ORDER BY document_id').fetchall()
        assert [tuple(row) for row in rows]==[('a','pending',3,'prior reason'),('b','failed',3,'prior reason'),('c','done',3,'prior reason')]

def test_import_history_uses_compact_boundary_without_consuming_live_chat(settings):
    from serein.compat.raw_archive import raw_archive
    preview=stage(settings.database,json.dumps(messages(2)),'history.json','auto',False)
    assert advance_import(settings,preview['id'])['inserted']==2
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM pipeline_import_boundaries').fetchone()[0]==1
        assert store.conn.execute("SELECT count(*) FROM raw_processing WHERE outcome='archived_only'").fetchone()[0]==0
    raw_archive(settings).ingest([
        {'source_event_id':'live-u','session_id':'live','role':'user','text':'new question',
         'created_at':'2026-09-26T12:00:00Z'},
        {'source_event_id':'live-a','session_id':'live','role':'assistant','text':'new answer',
         'created_at':'2026-09-26T12:01:00Z'}],source='live')
    task=asyncio.run(advance(settings.database,include_recent=True))
    assert task['role']=='track_router'
    assert set(router_texts(task))=={'new question','new answer'}

def test_completed_import_can_be_released_into_event_pipeline(settings):
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    preview=stage(settings.database,json.dumps(messages(2)),'backfill.json','auto',False)
    assert advance_import(settings,preview['id'])['inserted']==2
    before=client.get('/v1/imports').json()['items']
    item=next(row for row in before if row['id']==preview['id'])
    assert item['event_boundary_active'] is True
    released=client.post('/v1/imports/'+preview['id']+'/include-in-events',json={})
    assert released.status_code==200 and released.json()['released'] is True
    assert released.json()['originals']==2
    after=client.get('/v1/imports').json()['items']
    assert next(row for row in after if row['id']==preview['id'])['event_boundary_active'] is False
    task=asyncio.run(advance(settings.database,include_recent=True))
    assert task['role']=='track_router'
    assert set(router_texts(task))=={'  original 0\n','  original 1\n'}
    again=client.post('/v1/imports/'+preview['id']+'/include-in-events',json={})
    assert again.status_code==200 and again.json()['released'] is False


def test_legacy_file_markers_migrate_without_reopening_released_uploads(settings):
    from serein.imports import initialize_imports
    initialize_imports(settings.database)
    with Store(settings.database) as store:
        store.conn.execute("INSERT INTO pipeline_import_boundaries(upload_id,released) VALUES ('released',1)")
        store.conn.executemany('INSERT INTO raw_processing VALUES (?,?,?)',[
            (1,'file-import:held','archived_only'),(2,'file-import:released','archived_only'),
            (3,'legacy-originals:backup','archived_only'),(4,'file-import:done','settled')])
    initialize_imports(settings.database)
    initialize_imports(settings.database)
    with Store(settings.database,read_only=True) as store:
        assert dict(store.conn.execute('SELECT upload_id,released FROM pipeline_import_boundaries'))=={'held':0,'released':1}
        assert [row[0] for row in store.conn.execute('SELECT raw_id FROM raw_processing ORDER BY raw_id')]==[3,4]


def test_legacy_import_without_archived_marker_stays_released(settings):
    preview=stage(settings.database,json.dumps(messages(2)),'manually-restored.json','auto',False)
    assert advance_import(settings,preview['id'])['inserted']==2
    with Store(settings.database) as store:
        store.conn.execute('DELETE FROM pipeline_import_boundaries WHERE upload_id=?',(preview['id'],))
        store.conn.execute("DELETE FROM raw_processing WHERE outcome='archived_only' AND operation_id LIKE 'file-import:%'")
    from serein.imports import archive_imported_originals
    with Store(settings.database) as store:
        archive_imported_originals(store.conn)
        assert store.conn.execute('SELECT count(*) FROM pipeline_import_boundaries WHERE upload_id=?',(preview['id'],)).fetchone()[0]==0



def test_released_import_reports_only_its_own_auto_boundary(settings):
    from serein.work_tasks import work
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})

    def upload(name, count):
        data=client.post('/v1/imports/preview',json={'filename':name,'content':json.dumps(messages(count))}).json()
        task=client.post(f"/v1/imports/{data['id']}/continue").json()
        asyncio.run(work(settings,'import:'+data['id'],task['arguments']))
        return data['id']

    def summarize(identifier):
        receipt=client.post(f'/v1/imports/{identifier}/summarize').json()
        assert receipt['released']
        return asyncio.run(work(settings,'pipeline',receipt['task']['arguments']))

    client.patch('/v1/settings',json={'pipeline':{'auto_enabled':False}}).raise_for_status()
    old=upload('old.json',2)
    client.patch('/v1/settings',json={'pipeline':{'auto_enabled':True}}).raise_for_status()
    assert client.get('/v1/imports').json()['items'][0]['event_boundary_active']
    protected=summarize(old)
    assert protected['status']=='current' and '启用边界' in protected['note']

    new=upload('extended.json',4)  # first two are duplicates of the protected originals
    task=summarize(new)
    items={item['id']:item for item in client.get('/v1/imports').json()['items']}
    assert not items[old]['event_boundary_active']
    assert items[old]['auto_boundary_originals']==2
    assert items[new]['auto_boundary_originals']==0
    assert set(router_texts(task))=={'  original 2\n','  original 3\n'}


def test_import_summary_choice_runs_without_automatic_switch(settings):
    from serein.work_tasks import work, status
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    preview=stage(settings.database,json.dumps(messages(2)),'choice.json','auto',False)
    advance_import(settings,preview['id'])
    skipped=client.post('/v1/imports/'+preview['id']+'/skip-summary',json={})
    assert skipped.status_code==200 and skipped.json()['status']=='skipped'
    assert status(settings.database,'pipeline')['status']=='idle'
    item=next(row for row in client.get('/v1/imports').json()['items'] if row['id']==preview['id'])
    assert item['summary_choice']=='skip' and item['event_boundary_active']
    assert asyncio.run(advance(settings.database,include_recent=True))['status']=='current'
    response=client.post('/v1/imports/'+preview['id']+'/summarize',json={})
    assert response.status_code==200
    task=response.json()['task']
    assert task['status']=='queued' and task['arguments']['include_recent'] is True
    again=client.post('/v1/imports/'+preview['id']+'/summarize',json={}).json()
    assert again['task']['run_id']==task['run_id']
    result=asyncio.run(work(settings,'pipeline',task['arguments']))
    assert result['role']=='track_router'
    assert set(router_texts(result))=={'  original 0\n','  original 1\n'}
    from serein.imports import release_imported_originals
    with pytest.raises(ValueError,match='不能再跳过'):
        release_imported_originals(settings.database,preview['id'],skip=True)


@pytest.mark.parametrize('terminal',['current','settled_today','waiting_settlement_window','auto_paused','processed'])
def test_summary_request_during_running_pass_is_not_lost(settings,terminal):
    from serein.work_tasks import execute, enqueue, status, work
    from serein.imports import release_imported_originals
    preview=stage(settings.database,json.dumps(messages()),'racing.json','auto',False)
    advance_import(settings,preview['id'])
    async def ending_pass():
        release_imported_originals(settings.database,preview['id'])
        first=enqueue(settings.database,'pipeline',{'include_recent':True},followup_if_running=True)
        second=enqueue(settings.database,'pipeline',{'include_recent':True},followup_if_running=True)
        assert first['run_id']==second['run_id'] and second['status']=='running'
        return {'status':terminal}
    asyncio.run(execute(settings.database,'pipeline',ending_pass))
    task=status(settings.database,'pipeline')
    assert task['status']=='queued' and task['arguments']=={'include_recent':True}
    result=asyncio.run(execute(settings.database,'pipeline',lambda:work(settings,'pipeline',task['arguments']),queued_id=task['run_id']))
    assert result['role']=='track_router'
    assert len(result['request']['messages'])==2
    assert status(settings.database,'pipeline')['status']=='awaiting_agent'


@pytest.mark.parametrize('terminal',['awaiting_agent','paused','needs_repair','error'])
def test_summary_followup_does_not_retry_held_or_failed_tasks(settings,terminal):
    from serein.work_tasks import execute, enqueue, status
    async def held_pass():
        enqueue(settings.database,'pipeline',{'include_recent':True},followup_if_running=True)
        if terminal=='error':raise ValueError('synthetic failure')
        return {'status':terminal}
    if terminal=='error':
        with pytest.raises(ValueError,match='synthetic failure'):
            asyncio.run(execute(settings.database,'pipeline',held_pass))
    else:
        asyncio.run(execute(settings.database,'pipeline',held_pass))
    assert status(settings.database,'pipeline')['status']==('failed' if terminal=='error' else terminal)


def test_summary_choice_rejects_incomplete_operit_and_missing_imports(settings):
    from serein.imports import release_imported_originals
    preview=stage(settings.database,json.dumps(messages(26)),'unfinished.json','auto',False)
    advance_import(settings,preview['id'])
    for skip in (True,False):
        with pytest.raises(ValueError,match='先完成'):
            release_imported_originals(settings.database,preview['id'],skip=skip)
        with pytest.raises(ValueError,match='找不到'):
            release_imported_originals(settings.database,'missing',skip=skip)
    operit=stage(settings.database,json.dumps({'memories':[{'uuid':'synthetic-memory','title':'Example','content':'Synthetic text'}]}),'operit.json','operit',False)
    advance_import(settings,operit['id'])
    for skip in (True,False):
        with pytest.raises(ValueError,match='Operit'):
            release_imported_originals(settings.database,operit['id'],skip=skip)


def test_skip_only_affects_selected_import_and_not_live_originals(settings):
    from serein.imports import release_imported_originals
    from serein.compat.raw_archive import raw_archive
    first=stage(settings.database,json.dumps(messages()),'first.json','auto',False)
    other=messages();other['id']='other-session'
    second=stage(settings.database,json.dumps(other),'second.json','auto',False)
    for item in (first,second):advance_import(settings,item['id'])
    release_imported_originals(settings.database,first['id'],skip=True)
    release_imported_originals(settings.database,first['id'],skip=True)
    raw_archive(settings).ingest([{'source_event_id':'new-live','session_id':'live',
        'role':'user','text':'Synthetic live message','created_at':'2026-09-26T12:00:00Z'},
        {'source_event_id':'new-live-answer','session_id':'live','role':'assistant',
         'text':'Synthetic live answer','created_at':'2026-09-26T12:01:00Z'}],source='live')
    task=asyncio.run(advance(settings.database,include_recent=True))
    assert router_texts(task)==['Synthetic live message','Synthetic live answer']
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_events').fetchone()[0]==6
        assert store.conn.execute('SELECT count(*) FROM pipeline_import_boundaries WHERE released=0').fetchone()[0]==2
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==0


def test_summary_followup_respects_explicit_pause(settings):
    from serein.work_tasks import execute, enqueue, pause, status
    async def finishing():
        enqueue(settings.database,'pipeline',{'include_recent':True},followup_if_running=True)
        pause(settings.database,'pipeline')
        return {'status':'current'}
    asyncio.run(execute(settings.database,'pipeline',finishing))
    assert status(settings.database,'pipeline')['status']!='queued'


def test_duplicate_only_import_summary_does_not_queue_unrelated_work(settings):
    from serein.work_tasks import status
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})
    first=stage(settings.database,json.dumps(messages()),'first.json','auto',False)
    advance_import(settings,first['id'])
    second=stage(settings.database,json.dumps(messages(),indent=2),'duplicate.json','auto',False)
    assert second['id']!=first['id']
    assert advance_import(settings,second['id'])['inserted']==0
    response=client.post('/v1/imports/'+second['id']+'/summarize',json={})
    assert response.status_code==200 and response.json()['originals']==0
    assert status(settings.database,'pipeline')['status']=='idle'


@pytest.fixture
def summaries(settings):
    from serein.work_tasks import execute, status, work
    client=TestClient(create_app(settings,token='test',live=True),headers={'Authorization':'Bearer test'})

    def upload(name,session=None,count=2):
        data=messages(count)
        data['id']=session or name
        for entry in data['messages']:
            entry['id']=name+entry['id']
            entry['content']=name+' '+entry['role']
        item=client.post('/v1/imports/preview',json={'filename':name+'.json','content':json.dumps(data)}).json()
        task=client.post('/v1/imports/'+item['id']+'/continue').json()
        asyncio.run(work(settings,'import:'+item['id'],task['arguments']))
        return item['id']

    def click(identifier):
        return client.post('/v1/imports/'+identifier+'/summarize').json()['task']

    def run():
        task=status(settings.database,'pipeline')
        assert task['status']=='queued'
        return asyncio.run(execute(settings.database,'pipeline',lambda:work(settings,'pipeline',task['arguments']),
                                   queued_id=task['run_id']))
    return client,upload,click,run


def test_file_button_leaves_other_repair_for_continue(settings,summaries):
    from serein.imports import release_imported_originals
    client,upload,click,run=summaries
    release_imported_originals(settings.database,upload('foreign'))
    asyncio.run(advance(settings.database,include_recent=True))
    with Store(settings.database) as store:
        store.conn.execute("UPDATE pipeline_batches SET status='needs_repair'")
    click(upload('chosen'))
    assert router_texts(run())==['chosen user','chosen assistant']
    client.post('/v1/pipeline/next',json={}).raise_for_status()
    assert router_texts(run())==['foreign user','foreign assistant']


def test_file_button_preserves_order_and_mixed_frozen_batch(settings,summaries):
    from serein.imports import release_imported_originals
    client,upload,click,run=summaries
    release_imported_originals(settings.database,upload('earlier','shared'))
    later=upload('later','shared')
    click(later)
    assert '其他来源' in run()['note']
    task=asyncio.run(advance(settings.database,include_recent=True))
    assert len(router_texts(task))==4
    click(later)
    assert '冻结批次' in run()['note']
    assert asyncio.run(advance(settings.database,include_recent=True))['job_id']==task['job_id']
    click(upload('partial',count=1))
    assert '没有稳定' in run()['note']


def test_file_button_queues_distinct_files_once_while_busy(settings,summaries):
    from serein.work_tasks import execute, status
    client,upload,click,run=summaries
    a,b=upload('first'),upload('second')
    async def finishing():
        for item in (a,b,a,b):click(item)
        return {'status':'current'}
    asyncio.run(execute(settings.database,'pipeline',finishing))
    assert [run()['upload_id'],run()['upload_id']]==[a,b]
    assert status(settings.database,'pipeline')['status']!='queued'
    assert all('Agent' in item['summary_note'] for item in client.get('/v1/imports').json()['items'])


@pytest.mark.parametrize('when',['queued','running'])
def test_continue_behind_file_summaries_runs_once_after_both_files(settings,summaries,monkeypatch,when):
    from serein import work_tasks
    from serein.extensions import pipeline as p
    from test_public_features import ingest, output_for
    client,upload,click,run=summaries
    save_settings(settings.database,{'pipeline':{'auto_enabled':False}})
    ingest(settings)
    first,second,archived=upload('first'),upload('second'),upload('archived')
    click(first);click(second)

    def request_continue():
        for _ in range(2):
            client.post('/v1/pipeline/next',json={'include_recent':True}).raise_for_status()

    routers=[]
    async def runner(role,request):
        if role=='track_router':
            routers.append([m['content'] for m in request['messages']])
            if when=='running' and len(routers)==1:request_continue()
        return output_for(role,request)
    original=p._advance_frozen
    async def fake(*args,**kwargs):
        return await original(*args,**{**kwargs,'runner':runner})
    monkeypatch.setattr(p,'_advance_frozen',fake)
    if when=='queued':request_continue()
    assert run()['events']==1
    assert run()['events']==1
    assert routers==[['first user','first assistant'],['second user','second assistant']]
    assert run()['events']==1
    assert len(routers)==3
    assert work_tasks.status(settings.database,'pipeline')['status']=='completed'
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute('SELECT count(*) FROM raw_processing').fetchone()[0]==6
        assert store.conn.execute('SELECT released FROM pipeline_import_boundaries WHERE upload_id=?',(archived,)).fetchone()[0]==0


@pytest.mark.parametrize("history, continuation, new_topic", [
    (True, True, False), (False, True, False), (True, False, False), (True, True, True),
])
def test_file_summary_continues_only_within_upload(settings, summaries, history, continuation, new_topic):
    from serein.extensions.import_summary import advance_file
    from serein.imports import release_imported_originals
    from test_public_features import output_for
    _, upload, _, _ = summaries
    if continuation:
        save_settings(settings.database, {"pipeline": {"event_history_enabled": history,
                                                       "file_continuation_enabled": True}})
    continued = history and continuation and not new_topic
    other = upload("foreign", "shared")
    release_imported_originals(settings.database, other)
    seen = []
    async def runner(role, request):
        seen.append((role, request))
        if new_topic and role == "track_router" and request["active_tracks"]:
            # The Router can still choose a new activity on the same day.
            return output_for(role, {**request, "active_tracks": []})
        return output_for(role, request)
    assert asyncio.run(advance_file(settings.database, other, runner=runner))["events"] == 1
    seen.clear()
    # A single file crosses a frame boundary after twenty exchanges.
    chosen = upload("chosen", "shared", count=42)
    release_imported_originals(settings.database, chosen)
    for _ in range(2):
        result = asyncio.run(advance_file(settings.database, chosen, runner=runner))
        assert result.get("events") == 1, result
    assert "foreign" not in json.dumps(seen)
    tracks = [r["active_tracks"] for role, r in seen if role == "track_router"]
    assert list(map(len, tracks)) == [0, int(history and continuation)]
    bases = [r["component"]["base_event_candidates"] for role, r in seen if role == "event_curator"]
    assert list(map(len, bases)) == [0, int(continued)]
    with Store(settings.database, read_only=True) as store:
        counts = store.conn.execute("SELECT count(*) FROM fact_events e JOIN fact_event_sources s "
                                    "ON e.item_id=s.item_id WHERE e.status='active' GROUP BY e.item_id").fetchall()
    assert sorted(row[0] for row in counts) == ([2, 42] if continued else [2, 2, 40])


def test_file_button_keeps_previous_event_and_history_out_of_model(settings,summaries,monkeypatch):
    from serein.extensions import pipeline as p
    from serein.imports import release_imported_originals
    from test_public_features import output_for, synthetic_runner
    client,upload,click,run=summaries
    release_imported_originals(settings.database,upload('private-old','shared'))
    assert asyncio.run(advance(settings.database,include_recent=True,runner=synthetic_runner))['events']==1
    chosen=upload('chosen','shared')
    seen=[]
    async def runner(role,request):
        seen.append((role,request))
        if role=='event_curator' and not request.get('context_read'):
            c=request['component']
            return {'context_request':{'track_id':c['track_ids'][0],'before_message_id':c['messages'][0]['id'],
                                       'reason':'missing_subject'}}
        return output_for(role,request)
    original=p._advance_frozen
    async def fake(*args,**kwargs):
        return await original(*args,**{**kwargs,'runner':runner})
    monkeypatch.setattr(p,'_advance_frozen',fake)
    click(chosen)
    result=run()
    assert result['events']==1
    assert 'private-old' not in json.dumps(seen)
    assert any(r.get('context_read') and not r['component']['context_receipt']['read_source_ids']
               for role,r in seen if role=='event_curator')
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute("SELECT count(*) FROM fact_events WHERE status='active'").fetchone()[0]==2


@pytest.mark.parametrize("continue_file", [False, True])
def test_file_agent_submission_can_continue_without_switching_files(settings,summaries,continue_file):
    from serein.extensions.import_summary import advance_file
    from test_public_features import output_for, synthetic_runner
    from serein.imports import release_imported_originals
    client,upload,click,run=summaries
    save_settings(settings.database,{'features':{'pipeline_agent':True}})
    release_imported_originals(settings.database,upload('other'))
    chosen=upload('chosen', count=42 if continue_file else 2)
    if continue_file:
        save_settings(settings.database,{'pipeline':{'file_continuation_enabled':True}})
        release_imported_originals(settings.database,chosen)
        assert asyncio.run(advance_file(settings.database,chosen,runner=synthetic_runner))['events']==1
    click(chosen)
    for role in ('track_router','event_curator','event_writer'):
        run()
        task=client.get('/v1/pipeline/status').json()['result']
        assert task['role']==role and task['upload_id']==chosen
        if role=='event_curator':
            assert bool(task['request']['component']['base_event_candidates']) is continue_file
        client.post('/v1/extensions/pipeline_submit',json={'job_id':task['job_id'],
                    'output':output_for(role,task['request'])}).raise_for_status()
        click(task['upload_id'])
    assert run()['events']==1
    assert router_texts(asyncio.run(advance(settings.database,include_recent=True)))==['other user','other assistant']


@pytest.mark.parametrize('stop',['shutdown','expired','pause'])
def test_restart_only_picks_up_the_unclaimed_file(settings,summaries,monkeypatch,stop):
    from types import SimpleNamespace
    from serein import work_tasks as tasks
    from serein.extensions import pipeline as p
    from test_public_features import output_for
    client,upload,click,run=summaries
    db=settings.database
    save_settings(db,{'pipeline':{'auto_enabled':False}})
    a,b=upload('first'),upload('second')
    task=click(a)
    click(b);click(b)
    now=1000
    monkeypatch.setattr(tasks,'time',SimpleNamespace(time=lambda:now))
    started=asyncio.Event()
    routers=[]

    async def runner(role,request):
        if role=='track_router':
            routers.append(request['messages'][0]['content'])
            if len(routers)==1:
                started.set()
                await asyncio.Future()
        return output_for(role,request)
    original=p._advance_frozen
    async def fake(*args,**kwargs):
        return await original(*args,**{**kwargs,'runner':runner})
    monkeypatch.setattr(p,'_advance_frozen',fake)

    def poll():
        return [item for item in tasks.poll_work(db) if item['id']=='pipeline']

    async def interrupt():
        nonlocal now
        worker=asyncio.create_task(tasks.execute(db,'pipeline',
            lambda:tasks.work(settings,'pipeline',task['arguments']),queued_id=task['run_id']))
        try:
            await asyncio.wait_for(started.wait(),10)
            assert not poll()  # A live lease still owns the queue.
            client.post('/v1/pipeline/next',json={'include_recent':True}).raise_for_status()
            if stop=='pause':tasks.pause(db,'pipeline')
            if stop=='expired':
                now+=tasks.LEASE_SECONDS+1
                return poll()  # A new worker arrives before the old task unwinds.
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):await worker
        return poll()

    waiting=asyncio.run(interrupt())
    if stop=='pause':
        assert not waiting and not poll()
        return
    next_task,=waiting
    assert next_task['arguments']['upload_id']==b
    assert poll()[0]['run_id']==next_task['run_id']
    assert run()['events']==1
    assert routers==['first user','second user']
    assert not poll()  # Never replay the interrupted request or its global follow-up.
    with Store(db,read_only=True) as store:
        rows=store.conn.execute("""SELECT json_extract(r.metadata_json,'$.import_upload_id')
            FROM raw_events r JOIN raw_processing x ON x.raw_id=r.id""")
        assert [row[0] for row in rows]==[b,b]


def test_failing_file_does_not_restart_itself_or_drop_next_request(settings,summaries):
    from serein.work_tasks import execute, status
    client,upload,click,run=summaries
    a,b=upload('first'),upload('second')
    task=click(a)
    async def failing():
        click(b)
        click(a)
        raise ValueError('synthetic failure')
    with pytest.raises(ValueError,match='synthetic failure'):
        asyncio.run(execute(settings.database,'pipeline',failing,queued_id=task['run_id']))
    assert run()['upload_id']==b
    assert status(settings.database,'pipeline')['status']!='queued'
