import json
from pathlib import Path
import pytest
import httpx
from fastapi.testclient import TestClient
from serein.config import Settings
from serein.bootstrap import initialize
from serein.api.http import create_app
from serein.deployment import read_settings, task_model, identity
from serein.chat_context import ClientContext


@pytest.fixture
def deployment(tmp_path):
    settings=Settings(tmp_path/'memory.db',index=tmp_path/'index.db',writable=True)
    initialize(settings)
    app=create_app(settings,token='synthetic',live=True)
    return settings,TestClient(app,headers={'Authorization':'Bearer synthetic'})


def configure(client, **upstream):
    return client.patch('/v1/settings',json={
        'models':[{'id':'model-a','label':'Local Model','model':'synthetic-model','base_url':'http://127.0.0.1:9999/v1',
                   'api_key':'synthetic-provider-secret','prompt_cache':'openai'}],
                   'assignments':{'chat':'model-a','writer':'model-a'},'upstream':{'writer_enabled':True,**upstream}})


def test_current_time_defaults_and_timezone_validation(deployment):
    settings,client=deployment
    initial=client.get('/v1/settings').json()
    assert initial['features']['current_time'] is False
    assert initial['clock']=={'timezone':'Asia/Shanghai'}
    saved=client.patch('/v1/settings',json={'features':{'current_time':True},'clock':{'timezone':'Europe/Berlin'}})
    assert saved.status_code==200,saved.text
    assert saved.json()['features']['current_time'] is True
    assert saved.json()['clock']=={'timezone':'Europe/Berlin'}
    assert read_settings(settings.database)['clock']=={'timezone':'Europe/Berlin'}
    assert client.patch('/v1/settings',json={'clock':{'timezone':'Not/A_Timezone'}}).status_code==422


def test_nightly_arc_organization_is_opt_in(deployment):
    settings, client = deployment
    assert client.get('/v1/settings').json()['features']['narrative_nightly_organize'] is False
    saved = client.patch('/v1/settings', json={'features':{'narrative_nightly_organize':True}})
    assert saved.status_code == 200
    assert saved.json()['features']['narrative_nightly_organize'] is True
    assert read_settings(settings.database)['features']['narrative_nightly_organize'] is True


def test_compact_router_switch_roundtrips_and_survives_other_settings(deployment):
    settings, client = deployment
    assert client.get('/v1/settings').json()['pipeline']['router_compact_cards'] is False
    enabled = client.patch('/v1/settings', json={'pipeline': {'router_compact_cards': True}})
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()['pipeline']['router_compact_cards'] is True
    assert client.patch('/v1/settings', json={'pipeline': {'track_lookback_days': 5}}).status_code == 200
    assert read_settings(settings.database)['pipeline']['router_compact_cards'] is True
    for invalid in ('true', 1):
        assert client.patch('/v1/settings', json={'pipeline': {'router_compact_cards': invalid}}).status_code in (400, 422)
    # Like other optional pipeline fields, null is omitted by the PATCH API.
    unchanged = client.patch('/v1/settings', json={'pipeline': {'router_compact_cards': None}})
    assert unchanged.status_code == 200 and unchanged.json()['pipeline']['router_compact_cards'] is True
    disabled = client.patch('/v1/settings', json={'pipeline': {'router_compact_cards': False}})
    assert disabled.json()['pipeline']['router_compact_cards'] is False


def test_passage_settings_are_optional_strict_and_independent(deployment):
    from serein.configured_models import recall_settings
    from serein.deployment import save_settings
    settings,client=deployment
    initial=client.get('/v1/settings').json()
    expected_defaults = {
        'direct_threshold': .65, 'body_candidate_threshold': .5, 'cue_candidate_threshold': .55,
        'direct_pool_limit': 20, 'passages_enabled': False, 'passage_min_chars': 500,
        'embedding_batch_size': 16, 'embedding_concurrency': 1, 'index_catch_up': False,
        'embedding_min_interval_ms': 0,
        'cooldown_mode': 'rounds', 'cooldown_rounds': 5, 'cooldown_hours': 24,
    }
    for key, value in expected_defaults.items():
        assert initial['recall'][key] == value, key
    enabled=client.patch('/v1/settings',json={'recall':{'passages_enabled':True,'passage_min_chars':800}})
    assert enabled.status_code==200
    client.patch('/v1/settings',json={'recall':{'direct_threshold':.6}})
    assert recall_settings(settings)=={'passages_enabled':True,'passage_min_chars':800,'direct_threshold':.6}
    for field,values in {'passages_enabled':[1,'true',None],'passage_min_chars':[0,-1,1.5,100001,'500',True,None]}.items():
        for value in values:
            assert client.patch('/v1/settings',json={'recall':{field:value}}).status_code==422
            with pytest.raises(ValueError):save_settings(settings.database,{'recall':{field:value}})
    assert client.patch('/v1/settings',json={'recall':{'passages_enabled':False}}).json()['recall']['passage_min_chars']==800
    saved=client.patch('/v1/settings',json={'recall':{'embedding_min_interval_ms':1500}})
    assert saved.status_code==200 and client.get('/v1/settings').json()['recall']['embedding_min_interval_ms']==1500
    assert client.patch('/v1/settings',json={'recall':{'embedding_min_interval_ms':-1}}).status_code==422



def test_recall_threshold_persists_and_validates_without_repreparing(deployment):
    from serein.configured_models import effective_settings
    from serein.deployment import save_settings
    settings,client=deployment
    initial=client.get('/v1/settings').json()
    assert initial['recall']['direct_threshold']==.65
    assert read_settings(settings.database)['recall']=={}
    saved=client.patch('/v1/settings',json={'expected_version':initial['settings_version'],'recall':{'direct_threshold':.6}})
    assert saved.status_code==200,saved.text
    assert saved.json()['recall']['direct_threshold']==.6
    assert read_settings(settings.database)['recall']['direct_threshold']==.6
    assert effective_settings(settings).recall['direct_threshold']==.6
    assert not (settings.database.parent/'model-indexes').exists()
    for value in (-.1,1.1,True,'0.6',None):
        assert client.patch('/v1/settings',json={'recall':{'direct_threshold':value}}).status_code==422
    assert client.patch('/v1/settings',json={'recall':{'direct_threshold':.6,'unknown':1}}).status_code==422
    for value in (float('nan'),float('inf'),None,True):
        with pytest.raises(ValueError,match='Recall threshold'):
            save_settings(settings.database,{'recall':{'direct_threshold':value}})
    assert read_settings(settings.database)['settings_version']==saved.json()['settings_version']
    stale=client.patch('/v1/settings',json={'expected_version':initial['settings_version'],'recall':{'direct_threshold':.8}})
    assert stale.status_code==400
    assert client.get('/v1/settings').json()['recall']['direct_threshold']==.6
    assert client.patch('/v1/settings',json={'recall':{'direct_threshold':.65}}).status_code==200


def test_candidate_thresholds_default_persist_and_survive_old_client_updates(deployment):
    from serein.configured_models import effective_settings
    from serein.deployment import save_settings
    settings,client=deployment
    save_settings(settings.database,{'recall':{'direct_threshold':.62}})
    initial=client.get('/v1/settings').json()
    assert initial['recall']['direct_threshold']==.62
    assert initial['recall']['body_candidate_threshold']==.5
    assert initial['recall']['cue_candidate_threshold']==.55
    assert read_settings(settings.database)['recall']=={'direct_threshold':.62}
    saved=client.patch('/v1/settings',json={'recall':{
        'body_candidate_threshold':.47,'cue_candidate_threshold':.59}})
    assert saved.status_code==200,saved.text
    assert saved.json()['recall']['direct_threshold']==.62
    client.patch('/v1/settings',json={'recall':{'direct_threshold':.61}}).raise_for_status()
    current=client.get('/v1/settings').json()['recall']
    assert current == {**initial['recall'], 'direct_threshold': .61,
                       'body_candidate_threshold': .47, 'cue_candidate_threshold': .59}
    assert effective_settings(settings).recall['body_candidate_threshold']==.47
    assert not (settings.database.parent/'model-indexes').exists()
    for field in ('body_candidate_threshold','cue_candidate_threshold'):
        for value in (-.1,1.1,True,'0.6',None):
            assert client.patch('/v1/settings',json={'recall':{field:value}}).status_code==422


def test_unset_recall_threshold_preserves_toml(deployment):
    from dataclasses import replace
    from serein.configured_models import effective_settings
    settings,_=deployment
    settings=replace(settings,recall={'direct_threshold':.78,'max_cards':2})
    assert effective_settings(settings).recall==settings.recall
    client=TestClient(create_app(settings,token='synthetic',live=True),headers={'Authorization':'Bearer synthetic'})
    assert client.get('/v1/settings').json()['recall']['direct_threshold']==.78


def test_direct_pool_limit_persists_validates_and_overrides_toml(deployment):
    from dataclasses import replace
    from serein.configured_models import effective_settings
    from serein.deployment import save_settings
    from serein.recall.policy import RecallPolicy
    settings,client=deployment
    assert client.get('/v1/settings').json()['recall']['direct_pool_limit']==20
    configured=replace(settings,recall={'direct_pool_limit':30})
    assert RecallPolicy.from_config(effective_settings(configured).recall).direct_pool_limit==30
    for limit in (6,50,100):
        saved=client.patch('/v1/settings',json={'recall':{'direct_pool_limit':limit}})
        assert saved.status_code==200,saved.text
        assert saved.json()['recall']['direct_pool_limit']==limit
        assert RecallPolicy.from_config(effective_settings(configured).recall).direct_pool_limit==limit
    client.patch('/v1/settings',json={'recall':{'direct_threshold':.61}}).raise_for_status()
    assert client.get('/v1/settings').json()['recall']['direct_pool_limit']==100
    version=read_settings(settings.database)['settings_version']
    for value in (0,5,101,20.5,True,'30',None):
        assert client.patch('/v1/settings',json={'recall':{'direct_pool_limit':value}}).status_code==422
        with pytest.raises(ValueError,match='direct_pool_limit'):
            save_settings(settings.database,{'recall':{'direct_pool_limit':value}})
    assert read_settings(settings.database)['settings_version']==version
    assert not (settings.database.parent/'model-indexes').exists()


def test_pipeline_prompt_budget_accepts_large_context_models(deployment):
    settings,client=deployment
    saved=client.patch('/v1/settings',json={'pipeline':{'max_prompt_chars':300000,'event_writer_concurrency':2}})
    assert saved.status_code==200,saved.text
    assert saved.json()['pipeline']['max_prompt_chars']==300000
    assert saved.json()['pipeline']['event_writer_concurrency']==2
    assert read_settings(settings.database)['pipeline']['max_prompt_chars']==300000
    assert client.patch('/v1/settings',json={'pipeline':{'max_prompt_chars':4000000}}).status_code==200
    assert client.patch('/v1/settings',json={'pipeline':{'max_prompt_chars':4000001}}).status_code==422
    for value in (0,9,True,'2'):
        assert client.patch('/v1/settings',json={'pipeline':{'event_writer_concurrency':value}}).status_code==422


def test_recent_original_resume_limit_validation(deployment):
    _,client=deployment
    recent=client.patch('/v1/settings',json={'resume':{'recent_originals':True,'recent_original_limit':1}})
    assert recent.status_code==200 and recent.json()['resume']['pending_originals'] is False
    pending=client.patch('/v1/settings',json={'resume':{'pending_originals':True}})
    assert pending.status_code==200 and pending.json()['resume']['recent_originals'] is False
    both=client.patch('/v1/settings',json={'resume':{'recent_originals':True,'pending_originals':True}})
    assert both.status_code==200 and both.json()['resume']['recent_originals'] is True and both.json()['resume']['pending_originals'] is False
    assert client.patch('/v1/settings',json={'resume':{'recent_original_limit':50}}).status_code==200
    for value in (0,51,True,'20'):
        assert client.patch('/v1/settings',json={'resume':{'recent_original_limit':value}}).status_code==422


def test_retired_event_model_is_ignored_without_changing_saved_settings_on_read(deployment):
    from serein.core.store import Store, encode
    from serein.extensions.pipeline import ROLES
    settings,client=deployment
    response=client.patch('/v1/settings',json={
        'models':[{'id':'local','label':'Synthetic','model':'synthetic','base_url':'http://127.0.0.1:9/v1'}],
        'assignments':{**{role:'local' for role in ROLES},'event_evidence':'removed-model'},
        'pipeline':{'execution_mode':'api','auto_enabled':False}})
    assert response.status_code==200,response.text
    assert 'event_evidence' not in response.json()['assignments']
    with Store(settings.database) as store:
        saved=read_settings(settings.database)
        saved['assignments']['event_evidence']='removed-model'
        encoded=encode(saved)
        store.conn.execute("UPDATE background_state SET value_json=? WHERE name='deployment_settings'",(encoded,))
    state=client.get('/v1/settings').json()
    assert 'event_evidence' not in state['assignments'] and state['settings_version']==saved['settings_version']
    with Store(settings.database,read_only=True) as store:
        assert store.conn.execute("SELECT value_json FROM background_state WHERE name='deployment_settings'").fetchone()[0]==encoded
    assert client.patch('/v1/settings',json={'assignments':{'event_typo':'local'}}).status_code==422
    assert client.patch('/v1/settings',json={'assignments':{'event_writer':''}}).status_code==400
    stale=client.patch('/v1/settings',json={'expected_version':saved['settings_version']-1,'assignments':{'event_evidence':''}})
    assert stale.status_code==400 and '设置已在其他页面更新' in stale.text
    response=client.patch('/v1/settings',json={'assignments':{'event_evidence':'removed-model'}})
    assert response.status_code==200,response.text
    assert response.json()['pipeline']['auto_enabled'] is False


def test_names_models_and_secret_persistence(deployment):
    settings,client=deployment
    assert configure(client).status_code==200
    result=client.patch('/v1/settings',json={'identity':{'user_name':'Nori','ai_name':'Atlas'}})
    assert result.status_code==200
    assert 'synthetic-provider-secret' not in result.text
    assert result.json()['upstreams'][0]['api_key_configured'] is True
    assert identity(settings.database)['user_display_name']=='Nori'
    assert task_model(settings.database,'writer')['model']=='synthetic-model'
    from serein.compat.narratives import narrative_transaction
    with narrative_transaction(settings.database) as rolls:
        assert rolls.identity['ai_name']=='Atlas'
    public=client.get('/v1/settings').json()
    upstreams=public['upstreams']
    for model in upstreams:model.pop('api_key_configured')
    assert client.patch('/v1/settings',json={'models':[],'upstreams':upstreams}).status_code==200
    assert task_model(settings.database,'chat')['api_key']=='synthetic-provider-secret'
    upstreams[0]['api_key']=''
    assert client.patch('/v1/settings',json={'upstreams':upstreams}).status_code==200
    assert task_model(settings.database,'chat')['api_key']==''
    assert client.patch('/v1/settings',json={'upstreams':[]}).status_code==400
    assert client.patch('/v1/settings',json={'identity':{'user_name':' ','ai_name':'AI'}}).status_code==422
    assert client.patch('/v1/settings',json={'upstream':{'memory_enabled':True}}).status_code==409


def test_introductions_persist_independently_of_names(deployment):
    settings, client = deployment
    client.patch('/v1/settings', json={'identity': {'user_name': 'Nori', 'ai_name': 'Atlas'}}).raise_for_status()
    for field, text in [('user_description', '喜欢散步。\n也喜欢画画。'), ('ai_description', '一起记录沿途的故事。')]:
        client.patch('/v1/settings', json={'identity': {field: text}}).raise_for_status()
    reopened = TestClient(create_app(settings, token='synthetic', live=True), headers={'Authorization': 'Bearer synthetic'})
    saved = reopened.get('/v1/settings').json()['identity']
    assert saved == {'user_name': 'Nori', 'ai_name': 'Atlas', 'user_description': '喜欢散步。\n也喜欢画画。', 'ai_description': '一起记录沿途的故事。'}
    reopened.patch('/v1/settings', json={'identity': {'user_name': 'Renamed', 'ai_name': 'Atlas'}}).raise_for_status()
    cleared = reopened.patch('/v1/settings', json={'identity': {'ai_description': ''}}).json()['identity']
    assert cleared['user_description'] == saved['user_description']
    assert cleared['ai_description'] == '' and cleared['user_name'] == 'Renamed'


def test_meeting_date_persistence_and_validation(deployment):
    settings, client = deployment
    client.patch('/v1/settings', json={'identity': {'meeting_date': '2024-02-29'}}).raise_for_status()
    assert read_settings(settings.database)['identity']['meeting_date'] == '2024-02-29'
    client.patch('/v1/settings', json={'identity': {'user_name': 'Nori', 'ai_description': 'A short introduction'}}).raise_for_status()
    assert client.get('/v1/settings').json()['identity']['meeting_date'] == '2024-02-29'
    for invalid in ['2026-02-29', '20260910', '2026-9-1']:
        assert client.patch('/v1/settings', json={'identity': {'meeting_date': invalid}}).status_code == 422
    client.patch('/v1/settings', json={'identity': {'meeting_date': ''}}).raise_for_status()
    saved = read_settings(settings.database)['identity']
    assert saved['meeting_date'] == '' and saved['user_name'] == 'Nori'


def test_stacked_context_markers_stop_at_user_text():
    strip = ClientContext()._strip_leading_auto_context_markers
    pair = ' \n【 系统提示：设备 】\t<PROXY_SENDER name="phone"/>  '
    body = '原文【系统提示】<proxy_sender/>  '
    assert strip(pair * 20_000 + body) == body
    assert strip(pair * 2) == ''
    for literal in ('  普通正文', '<proxy_sender>', '【系统提示未结束', '<proxy_sender_extra/>'):
        assert strip(literal) == literal
    assert strip(pair + '<proxy_sender>' + body) == '<proxy_sender>' + body


def test_query_prefixes_and_operit_context_are_not_user_speech():
    context=ClientContext()
    text='<proxy_sender name="phone"/>【系统提示】书单改了什么？\n<attachment type="message_insert_extra_bundle">【当前天气】晴\n【固定规则】先给结论</attachment>'
    assert context._extract_current_turn_user_query([{'role':'user','content':text}])=='书单改了什么？'
    pure='<attachment type="message_insert_extra_bundle">【当前电量】70%</attachment>'
    assert context._extract_current_turn_user_query([{'role':'user','content':pure}])==''
    assert context._extract_current_turn_user_query([{'role':'user','content':text},{'role':'tool','content':'result','tool_call_id':'tool-a'}])==''


def test_operit_rewrite_preserves_ordinary_text_attachments():
    context = ClientContext()
    ordinary = '<attachment type="pasted_text">ordinary proof 【当前天气】 belongs to the pasted text</attachment>'
    auto = '<attachment type="message_insert_extra_bundle">【当前天气】Sunny\n【固定规则】Answer briefly</attachment>'
    for content in (f'Question\n{auto}\n{ordinary}', f'Question\n{ordinary}\n{auto}'):
        rewritten, stable, activity, debug = context._rewrite_operit_context_for_forward(
            [{'role':'user','content':content}])
        assert debug['applied'] is True
        assert ordinary in rewritten[-1]['content']
        assert auto not in rewritten[-1]['content']
        assert 'Answer briefly' in stable and 'Sunny' in activity
        assert 'ordinary proof' not in stable + activity
    rewritten, stable, activity, debug = context._rewrite_operit_context_for_forward(
        [{'role':'user','content':f'Question\n{ordinary}'}])
    assert rewritten[-1]['content'] == f'Question\n{ordinary}'
    assert not stable and not activity and debug['applied'] is False
    multiline = '<attachment type="pasted_text">\n【当前天气】This is quoted evidence\nKeep this line\n</attachment>'
    rewritten, _, activity, _ = context._rewrite_operit_context_for_forward(
        [{'role':'user','content':f'Question\n{auto}\n【当前天气】Cloudy\n{multiline}'}])
    assert multiline in rewritten[-1]['content']
    assert 'This is quoted evidence' not in activity


def test_mixed_operit_and_ordinary_attachments_reach_upstream(deployment, monkeypatch):
    _, client = deployment
    configure(client).raise_for_status()
    forwarded = []
    async def complete(model, payload, **options):
        forwarded.append(payload['messages'])
        return {'choices':[{'message':{'role':'assistant','content':'Synthetic reply'}}]}
    monkeypatch.setattr('serein.api.chat.complete', complete)
    ordinary = '<attachment type="pasted_text">Synthetic pasted evidence</attachment>'
    auto = '<attachment type="message_insert_extra_bundle">【当前天气】Sunny</attachment>'
    response = client.post('/v1/chat/completions', json={
        'messages':[{'role':'user','content':f'Question\n{auto}\n{ordinary}'}]})
    assert response.status_code == 200, response.text
    assert ordinary in forwarded[0][-1]['content']
    assert auto not in forwarded[0][-1]['content']
    assert 'Sunny' in forwarded[0][-1]['content']


@pytest.mark.parametrize('content,expected', [
    ('<worldbook><entry name="A">Old topic</entry><entry name="B">Other topic</entry></worldbook>Current question', 'Current question'),
    ('Before<worldbook>\n<entry name="A">First\nSecond</entry>\n<entry name="B">Third</entry>\n</worldbook>After', 'Before\nAfter'),
    ('<worldbook><entry name="A">Old</entry></worldbook>Question<worldbook><entry name="B">Other</entry></worldbook>', 'Question'),
    ('<WORLDBOOK source="opr"><entry name="A">Injected</entry></WORLDBOOK >Question', 'Question'),
    ('<worldbook><entry name="A">Only context</entry><entry name="B">More context</entry></worldbook>', ''),
    ([{'type':'text','text':'<worldbook><entry name="A">Context</entry>'},
      {'type':'input_text','text':'<entry name="B">More</entry></worldbook>Question'},
      {'type':'image_url','image_url':{'url':'https://example.invalid/synthetic.png'}}], 'Question'),
    ('Keep <entry name="example">ordinary text outside worldbook</entry>', 'Keep <entry name="example">ordinary text outside worldbook</entry>'),
    ('<proxy_sender name="phone"/>【系统提示】<worldbook><entry name="A">【当前天气】Synthetic</entry></worldbook>Question\n<attachment>App context</attachment>', 'Question'),
])
def test_worldbook_envelopes_are_excluded_from_recall_query(content, expected):
    from copy import deepcopy
    messages = [{'role':'user','content':content}]
    original = deepcopy(messages)
    assert ClientContext()._extract_current_turn_user_query(messages) == expected
    assert messages == original


@pytest.mark.parametrize('operit_enabled', [False, True])
@pytest.mark.parametrize('question', ['', 'Current reading question'])
def test_proxy_worldbook_is_not_a_recall_query_but_still_reaches_upstream(deployment, monkeypatch, operit_enabled, question):
    settings, client = deployment
    assert configure(client, operit_enabled=operit_enabled).is_success
    monkeypatch.setattr('serein.configured_models.memory_ready', lambda settings: True)
    queries, forwarded = [], []
    def recall(self, query, **options):
        queries.append(query)
        return {'context':'', 'selected_refs':[]}
    async def complete(model, payload, **options):
        forwarded.append(payload['messages'][-1]['content'])
        return {'choices':[{'message':{'role':'assistant','content':'Synthetic reply'}}]}
    monkeypatch.setattr('serein.application.Services.recall', recall)
    monkeypatch.setattr('serein.api.chat.complete', complete)
    worldbook = '<worldbook>\n<entry name="A">Synthetic old topic</entry>\n<entry name="B">Synthetic character context</entry>\n</worldbook>'
    original = worldbook + question
    response = client.post('/v1/chat/completions', json={
        'messages':[{'role':'user','content':original}], 'serein':{'memory':True,'window_id':'worldbook-test'}})
    assert response.status_code == 200, response.text
    assert queries == ([question] if question else [])
    assert forwarded == [original]


def test_proxy_replays_prefix_and_reasoning_on_tool_continuation(deployment,monkeypatch):
    settings,client=deployment
    assert configure(client).is_success
    assert client.patch('/v1/settings',json={'features':{'current_time':True},'clock':{'timezone':'Asia/Shanghai'}}).is_success
    clock_calls=[]
    def clock_context(timezone):
        clock_calls.append(timezone)
        return 'Serein current date and time: 2026-09-16T12:34:56+08:00 (Asia/Shanghai).'
    monkeypatch.setattr('serein.api.chat.current_time_context',clock_context)
    calls=[]
    async def complete(model,payload,**options):
        calls.append(json.loads(json.dumps(payload)))
        if len(calls)==1:
            message={'role':'assistant','content':None,'reasoning_content':'retained reasoning',
                     'tool_calls':[{'id':'tool-a','type':'function','function':{'name':'lookup','arguments':'{}'}}]}
        else:message={'role':'assistant','content':'done'}
        return {'choices':[{'message':message,'finish_reason':'tool_calls' if len(calls)==1 else 'stop'}]}
    monkeypatch.setattr('serein.api.chat.complete',complete)
    original=[{'role':'system','content':'Be concise.'},{'role':'user','content':'书单有什么？\n<attachment type="message_insert_extra_bundle">【固定规则】先给结论\n【当前天气】晴</attachment>'}]
    body={'messages':original,'tools':[{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]}
    first=client.post('/v1/chat/completions',headers={'X-Serein-Window-ID':'window-a'},json=body)
    assert first.status_code==200
    assistant=first.json()['choices'][0]['message'];assistant.pop('reasoning_content')
    second=client.post('/v1/chat/completions',headers={'X-Serein-Window-ID':'window-a'},
        json={**body,'messages':[*original,assistant,{'role':'tool','tool_call_id':'tool-a','content':'book list'}]})
    assert second.status_code==200
    assert second.headers['x-serein-context-replayed']=='true'
    assert clock_calls==['Asia/Shanghai']
    assert '2026-09-16T12:34:56+08:00' in calls[0]['messages'][-1]['content']
    assert calls[1]['messages'][:len(calls[0]['messages'])]==calls[0]['messages']
    assert calls[1]['messages'][-2]['reasoning_content']=='retained reasoning'
    assert 'message_insert_extra_bundle' in original[-1]['content']


def test_current_time_only_reaches_chat_context_not_raw_archive(deployment,monkeypatch):
    from serein.core.store import Store
    settings,client=deployment
    assert configure(client).is_success
    forwarded=[]
    async def complete(model,payload,**options):
        forwarded.append(payload['messages'][-1]['content'])
        return {'choices':[{'message':{'role':'assistant','content':'Synthetic reply'}}]}
    monkeypatch.setattr('serein.api.chat.complete',complete)
    monkeypatch.setattr('serein.api.chat.current_time_context',
        lambda timezone:f'Serein current date and time: 2026-09-16T06:07:08+09:00 ({timezone}).')
    monkeypatch.setattr('serein.configured_models.memory_ready',lambda settings:True)
    monkeypatch.setattr('serein.application.Services.recall',lambda *args,**options:{
        'context':'Synthetic recalled memory','selected_refs':['scene:synthetic']})
    off=client.post('/v1/chat/completions',headers={'X-Serein-Window-ID':'clock-off'},
        json={'messages':[{'role':'user','content':'Clock question off'}]})
    assert off.status_code==200 and 'Serein current date and time' not in forwarded[-1]
    client.patch('/v1/settings',json={'features':{'current_time':True},'clock':{'timezone':'Asia/Tokyo'}}).raise_for_status()
    on=client.post('/v1/chat/completions',headers={'X-Serein-Window-ID':'clock-on'},
        json={'messages':[{'role':'user','content':'Clock question on'}],'serein':{'memory':True}})
    assert on.status_code==200
    assert '2026-09-16T06:07:08+09:00 (Asia/Tokyo)' in forwarded[-1]
    assert forwarded[-1].index('Synthetic recalled memory') < forwarded[-1].index('Current user message:')
    assert forwarded[-1].index('Clock question on') < forwarded[-1].index('Serein current date and time')
    assert forwarded[-1].endswith('</serein_current_time>')
    with Store(settings.database,read_only=True) as store:
        archived='\n'.join(row[0] for row in store.conn.execute('SELECT text FROM raw_events ORDER BY id'))
    assert 'Clock question on' in archived
    assert 'Serein current date and time' not in archived


def test_streaming_usage_and_tool_deltas_survive(deployment,monkeypatch):
    settings,client=deployment;configure(client)
    original=httpx.AsyncClient
    events=[{'choices':[{'index':0,'delta':{'role':'assistant'},'finish_reason':None}]},
            {'choices':[{'index':0,'delta':{'content':'hello'},'finish_reason':None}]},
            {'choices':[{'index':0,'delta':{},'finish_reason':'stop'}]},
            {'choices':[],'usage':{'prompt_tokens':20,'prompt_tokens_details':{'cached_tokens':15}}}]
    raw=''.join('data: '+json.dumps(event)+'\n\n' for event in events)+'data: [DONE]\n\n'
    def handle(request):
        body=json.loads(request.content)
        assert body['prompt_cache_key']=='window-stream'
        assert request.headers['authorization']=='Bearer synthetic-provider-secret'
        return httpx.Response(200,text=raw,headers={'content-type':'text/event-stream'})
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(handle),**kwargs))
    response=client.post('/v1/chat/completions',headers={'X-Serein-Window-ID':'window-stream'},
        json={'messages':[{'role':'user','content':'hello'}],'stream':True})
    assert response.status_code==200
    assert 'cached_tokens' in response.text and 'hello' in response.text and '[DONE]' in response.text


def test_anthropic_cache_breakpoints_leave_current_turn_uncached():
    from serein.model_runtime import request_for
    payload={'messages':[{'role':'system','content':'Fixed instructions'},
        {'role':'user','content':'old '*6000},{'role':'assistant','content':'answer '*6000},
        {'role':'user','content':'previous '*6000},{'role':'assistant','content':'answer '*6000},
        {'role':'user','content':'current question'}], 'tools':[{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]}
    model={'model':'synthetic-sonnet','base_url':'http://127.0.0.1/v1','protocol':'anthropic','api_key':'synthetic',
           'prompt_cache':'anthropic-explicit','prompt_cache_retention':'1h'}
    url,headers,body=request_for(model,payload)
    assert url.endswith('/messages')
    assert body['system'][-1]['cache_control']=={'type':'ephemeral','ttl':'1h'}
    assert body['tools'][-1]['cache_control']=={'type':'ephemeral','ttl':'1h'}
    assert isinstance(body['messages'][-1]['content'],str)
    assert any(isinstance(row['content'],list) and row['content'][-1].get('cache_control') for row in body['messages'][:-1])


def test_memory_selection_and_success_receipt(deployment,monkeypatch):
    settings,client=deployment;configure(client)
    monkeypatch.setattr('serein.configured_models.memory_ready',lambda settings:True)
    calls=[]
    def recall(self,query,**options):
        calls.append((query,options));return {'context':'A synthetic reading plan','selected_refs':['scene:synthetic']}
    monkeypatch.setattr('serein.application.Services.recall',recall)
    async def complete(model,payload,**options):
        assert payload['messages'][-1]['content'].startswith('<serein_live_context>')
        return {'choices':[{'message':{'role':'assistant','content':'Answer'}}]}
    monkeypatch.setattr('serein.api.chat.complete',complete)
    body={'messages':[{'role':'user','content':'What was the reading plan?<attachment type="message_insert_extra_bundle">【当前电量】60%</attachment>'}],
          'serein':{'memory':True,'window_id':'memory-window'}}
    response=client.post('/v1/chat/completions',json=body)
    assert response.status_code==200
    assert calls[0][0]=='What was the reading plan?'
    ledger=client.get('/v1/host/deliveries').json()['items']
    assert ledger[0]['delivered_ids']==['scene:synthetic']
    assert ledger[0]['delivery_target']=='upstream_model'


@pytest.mark.parametrize('headers,options,expected', [
    ({}, {}, 'main'),
    ({'X-Serein-Window-ID': '   '}, {'window_id': ' '}, 'main'),
    ({'X-Serein-Window-ID': 'explicit'}, {}, 'explicit'),
    ({'X-Ombre-Session-Id': 'old-client'}, {}, 'old-client'),
    ({'X-Serein-Window-ID': 'header'}, {'window_id': 'body'}, 'body'),
])
def test_window_fallback_memory_and_optional_feature_rounds(deployment, monkeypatch, headers, options, expected):
    from serein.chat_features import current_round
    from serein.deployment import save_settings
    settings, client = deployment
    configure(client)
    save_settings(settings.database, {'features': {'memos': True, 'persona': True, 'anti_retreat': True}})
    monkeypatch.setattr('serein.configured_models.memory_ready', lambda settings: True)
    monkeypatch.setattr('serein.application.Services.recall', lambda *args, **kwargs:
        {'context': 'Synthetic source', 'selected_refs': ['scene:fixture']})
    observed = []
    async def prepare(database, window_id, query, messages):
        observed.append(window_id)
        return '', {'round': current_round(database, window_id) + 1, 'memo_ids': []}
    async def after_reply(*args, **kwargs):
        pass
    async def complete(model, payload, **kwargs):
        assert kwargs['window_id'] == expected
        assert 'serein' not in payload
        return {'choices': [{'message': {'role': 'assistant', 'content': 'Answer'}}]}
    monkeypatch.setattr('serein.chat_features.prepare', prepare)
    monkeypatch.setattr('serein.chat_features.after_reply', after_reply)
    monkeypatch.setattr('serein.api.chat.complete', complete)
    for question in ('First question', 'Next question'):
        response = client.post('/v1/chat/completions', headers=headers, json={
            'messages': [{'role': 'user', 'content': question}], 'serein': {'memory': True, **options}})
        assert response.status_code == 200, response.text
    assert observed == [expected, expected] and current_round(settings.database, expected) == 2
    ledger = client.get('/v1/host/deliveries').json()['items']
    assert all(row['window_id'] == expected for row in ledger)


def test_explicit_window_length_is_still_validated(deployment):
    _, client = deployment
    configure(client)
    response = client.post('/v1/chat/completions', json={'messages': [{'role':'user','content':'hello'}],
        'serein': {'window_id':'x' * 201}})
    assert response.status_code == 400


def test_selected_embedding_prepares_separate_index(deployment,monkeypatch):
    settings,client=deployment
    configure(client)
    assert client.patch('/v1/settings',json={'assignments':{'embedding':'model-a','reranker':'model-a'}}).is_success
    original=httpx.Client
    def handle(request):
        body=json.loads(request.content);inputs=body['input']
        count=len(inputs) if isinstance(inputs,list) else 1
        return httpx.Response(200,json={'model':'synthetic-model','data':[{'index':i,'embedding':[1.,0.,0.,0.]} for i in range(count)]})
    monkeypatch.setattr(httpx,'Client',lambda **kwargs:original(transport=httpx.MockTransport(handle),**kwargs))
    response=client.post('/v1/settings/prepare-memory')
    assert response.status_code==200,response.text
    assert client.get('/v1/settings').json()['memory_ready'] is True
    from serein.configured_models import effective_settings
    prepared=effective_settings(settings)
    assert prepared.index!=settings.index and prepared.index.is_file()
    assert prepared.embedding['api_key']=='synthetic-provider-secret'
    assert client.patch('/v1/settings',json={'upstream':{'memory_enabled':True}}).is_success
    config=client.get('/v1/settings').json();upstream=config['upstreams'][0];upstream.pop('api_key_configured')
    assert client.patch('/v1/settings',json={'models':[],'upstreams':[upstream]}).is_success
    assert client.get('/v1/settings').json()['memory_ready'] is True
    upstream['models'][0]['upstream_model']='different-model'
    assert client.patch('/v1/settings',json={'models':[],'upstreams':[upstream]}).is_success
    assert client.get('/v1/settings').json()['memory_ready'] is False
    assert client.get('/v1/settings').json()['upstream']['memory_enabled'] is False
    assert prepared.index.is_file()


def test_anthropic_task_limits_are_independent_and_below_explicit_request_limits(deployment):
    from serein.deployment import structured_task_model
    from serein.model_runtime import request_for

    settings, client = deployment
    model = {'id':'native', 'label':'Native', 'model':'synthetic', 'protocol':'anthropic',
             'base_url':'http://127.0.0.1:9999/v1'}
    roles = ('operit_tagging', 'relations', 'chat', 'dreams')
    config = client.patch('/v1/settings', json={
        'models':[model], 'assignments':dict.fromkeys(roles, 'native')}).raise_for_status().json()
    assert config['anthropic_task_max_tokens'] == {'operit_tagging':4096, 'relations':4096}
    for task, limit in [('operit_tagging', 3072), ('relations', 6144)]:
        client.patch('/v1/settings', json={'anthropic_task_max_tokens':{task:limit}}).raise_for_status()
    state = read_settings(settings.database)
    assert state['anthropic_task_max_tokens'] == {'operit_tagging':3072, 'relations':6144}
    for invalid in [{'relations':0}, {'operit_tagging':True}, {'chat':1024}]:
        assert client.patch('/v1/settings', json={'anthropic_task_max_tokens':invalid}).status_code == 422

    def payload(selected, **options):
        return request_for(selected, {'messages':[{'role':'user', 'content':'Hello'}], **options})[2]

    for task, limit in state['anthropic_task_max_tokens'].items():
        selected = structured_task_model(state, task)
        assert payload(selected)['max_tokens'] == limit
        assert payload(selected, max_completion_tokens=777)['max_tokens'] == 777
        assert payload(selected, max_tokens=555, max_completion_tokens=777)['max_tokens'] == 555
    for task in ('chat', 'dreams'):
        assert payload(task_model(settings.database, task))['max_tokens'] == 1024

    client.patch('/v1/settings', json={'models':[{**model, 'protocol':'openai'}]}).raise_for_status()
    for task in ('relations', 'operit_tagging'):
        body = payload(structured_task_model(read_settings(settings.database), task))
        assert 'max_tokens' not in body and 'max_completion_tokens' not in body


@pytest.mark.parametrize('stop_reason, content, expected', [
    ('end_turn', '{"domain":null,"entities":[],"edges":[]}', 'done'),
    ('end_turn', 'synthetic-private-marker', 'JSON'),
    ('max_tokens', '{"edges":', '截断'),
    ('max_tokens', '{"domain":null,"entities":[],"edges":[]}', '截断'),
    ('max_tokens', '', '截断'),
])
def test_anthropic_tagging_and_scene_jobs_report_actual_stop_reason(deployment, monkeypatch, stop_reason, content, expected):
    import asyncio
    from serein.compat.jobs import BackgroundJobs, update_scene_jobs
    from serein.import_tagging import process

    settings, client = deployment
    client.patch('/v1/settings', json={'upstreams':[{
        'name':'Example', 'protocol':'anthropic', 'base_url':'http://127.0.0.1:9999/v1',
        'models':['tagger', 'linker']}], 'assignments':{'operit_tagging':'tagger', 'relations':'linker'}}).raise_for_status()
    jobs = BackgroundJobs(settings, features={'relations'})
    client.patch('/v1/settings', json={'anthropic_task_max_tokens':{'relations':5120}}).raise_for_status()
    for title in ('Synthetic A', 'Synthetic B'):
        client.post('/v1/tools/call', json={'name':'write_scene', 'arguments':{
            'title':title, 'content':title + ' by the window.', 'cues':['window']}}).raise_for_status()

    sent = []
    def handle(request):
        body = json.loads(request.content)
        sent.append((request.url.path, body['model'], body['max_tokens']))
        return httpx.Response(200, json={'stop_reason':stop_reason,
            'content':[{'type':'text', 'text':content}] if content else []})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw:original(transport=httpx.MockTransport(handle), **kw))
    for _ in range(2):
        asyncio.run(process(settings.database))
        asyncio.run(update_scene_jobs(settings, jobs.linker))
    assert sorted(sent) == [('/v1/messages','linker',5120)] * 2 + [('/v1/messages','tagger',4096)] * 2
    tagging = client.get('/v1/imports').raise_for_status().json()
    failed = client.get('/api/scene-edge-proposals?status=error').raise_for_status().json()['failed_jobs']
    if expected == 'done':
        assert tagging['tagging'] == {'done':2} and not failed
    else:
        assert len(tagging['tagging_errors']) == len(failed) == 2
        for entry in tagging['tagging_errors'] + failed:
            assert expected in entry['error'] and 'synthetic-private-marker' not in entry['error']
            if expected == '截断':
                assert '配置' in entry['error'] and '输出上限' in entry['error']
        reason = 'output_truncated' if expected == '截断' else 'invalid_json_contract'
        assert all(job['attempts'][0]['status'] == reason for job in failed)


def test_optional_jobs_use_selected_models(deployment,monkeypatch):
    import asyncio
    settings,client=deployment;configure(client)
    assignments={name:'model-a' for name in ('relations','dreams','narrative_scout','event_pipeline')}
    assert client.patch('/v1/settings',json={'assignments':assignments}).is_success
    from serein.compat.jobs import BackgroundJobs
    from serein.model_runtime import TaskClient
    jobs=BackgroundJobs(settings,features={'relations','dreams','narrative_scout'})
    assert isinstance(jobs.linker.providers[0]['client'],TaskClient)
    assert isinstance(jobs.dreams.client,TaskClient)
    assert jobs.scout._narrative_revision_scan_settings()['enabled'] is True
    assert '{ai_name}' not in jobs.scout.role_rules()
    captured=[]
    async def complete(model,payload,**options):
        captured.append(model['model'])
        assert payload['thinking']=={'type':'disabled'} and 'extra_body' not in payload
        return {'choices':[{'message':{'content':'{"status":"ok"}'}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)
    result=asyncio.run(jobs.dreams.client.chat.completions.create(model='stale',messages=[],extra_body={'thinking':{'type':'disabled'}}))
    assert captured==['synthetic-model']
    assert result.choices[0].message.content=='{"status":"ok"}'


def test_native_task_options_and_cache_validation(deployment):
    from serein.model_runtime import non_thinking_options, request_for
    from serein.api.settings import ModelEntry
    model={'id':'native','label':'Native','model':'synthetic','base_url':'http://127.0.0.1/v1','protocol':'anthropic'}
    _,_,body=request_for(model,{'messages':[{'role':'user','content':'write'}],
        'thinking':{'type':'disabled'},'max_completion_tokens':4096})
    assert body['thinking']=={'type':'disabled'} and body['max_tokens']==4096
    assert non_thinking_options({'model':'deepseek-flash','base_url':'https://api.deepseek.com'})=={
        'thinking':{'type':'disabled'}}
    assert non_thinking_options({'model':'deepseek-ai/DeepSeek-V4-Flash','base_url':'https://api.siliconflow.cn/v1'})=={
        'enable_thinking':False}
    assert non_thinking_options({'model':'ordinary','base_url':'https://provider.example/v1'})=={}
    _,_,deepseek_anthropic=request_for({'id':'deepseek','model':'deepseek-flash',
        'base_url':'https://api.deepseek.com/anthropic','protocol':'anthropic'},
        {'messages':[{'role':'user','content':'extract'}],
         **non_thinking_options({'model':'deepseek-flash','base_url':'https://api.deepseek.com/anthropic','protocol':'anthropic'})})
    assert deepseek_anthropic['reasoning']=={'effort':'none'}
    with pytest.raises(ValueError):ModelEntry(**model,prompt_cache='openai')
    with pytest.raises(ValueError):ModelEntry(**model,prompt_cache='anthropic',prompt_cache_retention='24h')


def test_deepseek_tool_requests_fill_only_missing_reasoning_content_without_mutating_input():
    from serein.model_runtime import deepseek_tool_reasoning_compat, request_for
    model={'model':'deepseek-ai/DeepSeek-V4-Flash','base_url':'https://api.siliconflow.cn/v1','protocol':'openai'}
    payload={'tools':[{'type':'function','function':{'name':'lookup'}}], 'messages':[
        {'role':'user','content':'question'},
        {'role':'assistant','content':'first answer'},
        {'role':'assistant','content':None,'reasoning_content':None,'tool_calls':[{'id':'a'}]},
        {'role':'assistant','content':'kept','reasoning_content':'actual reasoning'},
        {'role':'tool','tool_call_id':'a','content':'result'},
    ]}
    patched,count=deepseek_tool_reasoning_compat(model,payload,window_id='operit-window')
    assert count==2
    assert [message.get('reasoning_content') for message in patched['messages'] if message.get('role')=='assistant']==[
        '', '', 'actual reasoning']
    assert 'reasoning_content' not in payload['messages'][1]
    assert payload['messages'][2]['reasoning_content'] is None
    unchanged,count=deepseek_tool_reasoning_compat(
        {'model':'ordinary','base_url':'https://provider.example/v1','protocol':'openai'},payload)
    assert unchanged is payload and count==0
    patched,count=deepseek_tool_reasoning_compat(model,{**payload,'tools':[]})
    assert count==2 and patched['messages'][2]['reasoning_content']==''
    _,_,forwarded=request_for({**model,'api_key':'synthetic'},payload,window_id='operit-window')
    assert [message.get('reasoning_content') for message in forwarded['messages'] if message.get('role')=='assistant']==[
        '', '', 'actual reasoning']


@pytest.mark.parametrize('model,expected',[
    ({'model':'deepseek-chat','base_url':'https://api.deepseek.com/v1','protocol':'openai'},
     {'thinking':{'type':'disabled'}}),
    ({'model':'deepseek-ai/DeepSeek-V4-Flash','base_url':'https://api.siliconflow.cn/v1','protocol':'openai'},
     {'enable_thinking':False}),
    ({'model':'deepseek-chat','base_url':'https://api.deepseek.com/anthropic','protocol':'anthropic'},
     {'reasoning':{'effort':'none'}}),
    ({'model':'ordinary','base_url':'https://provider.example/v1','protocol':'openai'},{}),
])
def test_persona_task_replaces_legacy_thinking_with_provider_option(deployment,monkeypatch,model,expected):
    import asyncio
    from serein.model_runtime import TaskClient
    settings,_=deployment;captured=[]
    selected={**model,'id':'persona','label':'Persona','api_key':''}
    monkeypatch.setattr('serein.model_runtime.task_model',lambda database,task:selected)
    async def complete(chosen,payload,**options):
        captured.append(payload)
        return {'choices':[{'message':{'content':'{}'}}]}
    monkeypatch.setattr('serein.model_runtime.complete',complete)
    asyncio.run(TaskClient(settings.database,'persona').create(messages=[],
        extra_body={'thinking':{'type':'disabled'}},response_format={'type':'json_object'}))
    private={key:captured[0][key] for key in ('thinking','reasoning','enable_thinking') if key in captured[0]}
    assert private==expected
    assert captured[0]['response_format']=={'type':'json_object'}


def test_legacy_models_explicit_null_clears_tokenizer_but_omission_preserves_it(deployment):
    from serein.api.settings import SettingsPatch
    from serein.deployment import save_settings
    settings,client=deployment
    model={'id':'embed','label':'Embedding','model':'synthetic','base_url':'http://127.0.0.1',
           'tokenizer':{'path':'synthetic-local','max_tokens':24}}
    assert client.patch('/v1/settings',json={'models':[model]}).status_code==200
    omitted={k:v for k,v in model.items() if k!='tokenizer'}
    assert client.patch('/v1/settings',json={'models':[omitted]}).status_code==200
    assert read_settings(settings.database)['models'][0]['tokenizer']==model['tokenizer']
    cleared={**model,'tokenizer':None}
    serialized=SettingsPatch(models=[cleared]).model_dump(exclude_none=True)
    assert serialized['models'][0]['tokenizer'] is None
    assert client.patch('/v1/settings',json={'models':[cleared]}).status_code==200
    assert read_settings(settings.database)['models'][0].get('tokenizer') is None
    # Same legacy serialization/storage contract without HTTP, as reported.
    save_settings(settings.database,SettingsPatch(models=[model]).model_dump(exclude_none=True))
    save_settings(settings.database,SettingsPatch(models=[cleared]).model_dump(exclude_none=True))
    assert read_settings(settings.database)['models'][0].get('tokenizer') is None


def reasoning_tool_message(call_id, reasoning=None, *, arguments='{}', name='lookup'):
    call = {'type':'function', 'function':{'name':name, 'arguments':arguments}}
    if call_id is not None:
        call['id'] = call_id
    message = {'role':'assistant', 'content':None, 'tool_calls':[call]}
    if reasoning is not None:
        message['reasoning_content'] = reasoning
    return message


def restore_reasoning(context, *messages, session='window-a'):
    context._restore_cached_reasoning_content(session, [*messages, {'role':'tool', 'content':'synthetic result'}])


@pytest.mark.parametrize('reverse', [False, True])
def test_reasoning_cache_repeated_arguments_keep_each_call_original(reverse):
    context = ClientContext()
    first = reasoning_tool_message('call-a', 'original A')
    second = reasoning_tool_message('call-b', 'original B')
    for message in (first, second):
        context._update_reasoning_cache('window-a', message)
    missing = [reasoning_tool_message('call-a'), reasoning_tool_message('call-b')]
    restore_reasoning(context, *reversed(missing) if reverse else missing)
    assert [message['reasoning_content'] for message in missing] == ['original A', 'original B']


@pytest.mark.parametrize('replayed_id', ['rewritten-id', None, ''])
def test_reasoning_cache_unique_call_allows_rewritten_or_missing_id(replayed_id):
    context = ClientContext()
    context._update_reasoning_cache('window-a', reasoning_tool_message('original-id', 'original', arguments='{"a":1,"b":2}'))
    replay = reasoning_tool_message(replayed_id, arguments=' { "b": 2, "a": 1 } ')
    restore_reasoning(context, replay)
    assert replay['reasoning_content'] == 'original'


@pytest.mark.parametrize('cached_ids', [('call-a','call-b'), (None,None), ('reused','reused')])
@pytest.mark.parametrize('replayed_id', ['rewritten-id', None])
def test_reasoning_cache_ambiguous_cache_never_guesses(cached_ids, replayed_id):
    context = ClientContext()
    for call_id, text in zip(cached_ids, ('original A','original B')):
        context._update_reasoning_cache('window-a', reasoning_tool_message(call_id, text))
    replay = reasoning_tool_message(replayed_id)
    restore_reasoning(context, replay)
    assert 'reasoning_content' not in replay


@pytest.mark.parametrize('same_id', [False, True])
def test_reasoning_cache_duplicate_incoming_calls_do_not_share_one_entry(same_id):
    context = ClientContext()
    context._update_reasoning_cache('window-a', reasoning_tool_message('call-a', 'original'))
    first = reasoning_tool_message('call-a' if same_id else 'rewritten-a')
    second = reasoning_tool_message('call-a' if same_id else 'rewritten-b')
    restore_reasoning(context, first, second)
    assert 'reasoning_content' not in first and 'reasoning_content' not in second


def test_reasoning_cache_exact_id_wins_without_lending_to_unknown_same_arguments():
    context = ClientContext()
    context._update_reasoning_cache('window-a', reasoning_tool_message('call-a', 'original A'))
    exact = reasoning_tool_message('call-a')
    unknown = reasoning_tool_message('rewritten-b')
    restore_reasoning(context, exact, unknown)
    assert exact['reasoning_content'] == 'original A'
    assert 'reasoning_content' not in unknown


def test_reasoning_cache_known_id_with_changed_arguments_does_not_fall_back():
    context = ClientContext()
    context._update_reasoning_cache('window-a', reasoning_tool_message('call-a', 'original A', arguments='{"x":1}'))
    context._update_reasoning_cache('window-a', reasoning_tool_message('call-b', 'original B', arguments='{"x":2}'))
    altered = reasoning_tool_message('call-a', arguments='{"x":2}')
    restore_reasoning(context, altered)
    assert 'reasoning_content' not in altered


def test_reasoning_cache_reused_id_is_ambiguous_even_with_exact_match():
    context = ClientContext()
    for text in ('original A','original B'):
        context._update_reasoning_cache('window-a', reasoning_tool_message('reused', text))
    replay = reasoning_tool_message('reused')
    restore_reasoning(context, replay)
    assert 'reasoning_content' not in replay


@pytest.mark.parametrize('changed', ['swapped_ids','partial_batch','malformed'])
def test_reasoning_cache_does_not_restore_changed_or_malformed_batches(changed):
    context = ClientContext()
    batch = reasoning_tool_message('call-a', 'batch original')
    batch['tool_calls'].extend(reasoning_tool_message('call-b')['tool_calls'])
    context._update_reasoning_cache('window-a', batch)
    replay = json.loads(json.dumps(batch))
    replay.pop('reasoning_content')
    if changed == 'swapped_ids':
        replay['tool_calls'].reverse()
    elif changed == 'partial_batch':
        replay['tool_calls'].pop()
    else:
        replay['tool_calls'].append(None)
    restore_reasoning(context, replay)
    assert 'reasoning_content' not in replay


def test_reasoning_cache_preserves_existing_fields_and_deepcopies_details():
    context = ClientContext()
    original = reasoning_tool_message('call-a', 'cached original')
    original['reasoning_details'] = [{'type':'reasoning.text','text':'cached detail'}]
    context._update_reasoning_cache('window-a', original)
    original['reasoning_details'][0]['text'] = 'changed after caching'
    replay = reasoning_tool_message('call-a', 'client original')
    restore_reasoning(context, replay)
    assert replay['reasoning_content'] == 'client original'
    assert replay['reasoning_details'][0]['text'] == 'cached detail'
    replay['reasoning_details'][0]['text'] = 'changed after restoring'
    again = reasoning_tool_message('call-a')
    restore_reasoning(context, again)
    assert again['reasoning_details'][0]['text'] == 'cached detail'


def test_reasoning_cache_keeps_window_isolation_and_final_reply_cleanup():
    context = ClientContext()
    context._update_reasoning_cache('window-a', reasoning_tool_message('call-a', 'original'))
    other_window = reasoning_tool_message('call-a')
    restore_reasoning(context, other_window, session='window-b')
    assert 'reasoning_content' not in other_window
    context._update_reasoning_cache('window-a', {'role':'assistant','content':'final answer','reasoning_content':'final reasoning'})
    after_final = reasoning_tool_message('call-a')
    restore_reasoning(context, after_final)
    assert 'reasoning_content' not in after_final
    assert 'window-a' not in context.pending_tool_reasoning


def test_proxy_repeated_same_tool_arguments_restore_originals_before_forwarding(deployment, monkeypatch):
    settings, client = deployment
    assert configure(client).is_success
    forwarded = []
    responses = [reasoning_tool_message('call-a', 'original A'), reasoning_tool_message('call-b', 'original B'),
                 {'role':'assistant','content':'done'}]
    async def complete(model, payload, **options):
        forwarded.append(json.loads(json.dumps(payload)))
        return {'choices':[{'message':responses[len(forwarded)-1]}]}
    monkeypatch.setattr('serein.api.chat.complete', complete)
    messages = [{'role':'user','content':'Perform the synthetic lookup twice.'}]
    for index in range(3):
        response = client.post('/v1/chat/completions', headers={'X-Serein-Window-ID':'repeat-test'},
            json={'messages':messages,'tools':[{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]})
        assert response.status_code == 200, response.text
        assistant = response.json()['choices'][0]['message']
        if index < 2:
            assert assistant.pop('reasoning_content') == f'original {"AB"[index]}'
            messages.extend([assistant, {'role':'tool','tool_call_id':f'call-{"ab"[index]}','content':'synthetic result'}])
    assert [message['reasoning_content'] for message in forwarded[-1]['messages'] if message['role']=='assistant'] == [
        'original A', 'original B']


def test_reasoning_cache_call_without_reasoning_blocks_borrowing_another_call():
    context = ClientContext()
    context._update_reasoning_cache('window-a', reasoning_tool_message('call-a', 'original A'))
    context._update_reasoning_cache('window-a', reasoning_tool_message('call-b'))
    exact_without_reasoning = reasoning_tool_message('call-b')
    rewritten = reasoning_tool_message('rewritten-id')
    restore_reasoning(context, exact_without_reasoning)
    restore_reasoning(context, rewritten)
    assert 'reasoning_content' not in exact_without_reasoning
    assert 'reasoning_content' not in rewritten
    exact_original = reasoning_tool_message('call-a')
    restore_reasoning(context, exact_original)
    assert exact_original['reasoning_content'] == 'original A'


def test_reasoning_cache_does_not_store_partially_malformed_tool_batches():
    context = ClientContext()
    malformed = reasoning_tool_message('call-a', 'must not be restored')
    malformed['tool_calls'].append(None)
    context._update_reasoning_cache('window-a', malformed)
    replay = reasoning_tool_message('call-a')
    restore_reasoning(context, replay)
    assert 'reasoning_content' not in replay


def configure_reasoning_routes(client):
    routes = [
        {'id':'auto-ds','upstream_model':'deepseek-synthetic','label':'auto route'},
        {'id':'opaque-on','upstream_model':'opaque-chat','label':'on route','reasoning_content_compat':'on'},
        {'id':'ds-off','upstream_model':'deepseek-synthetic-off','label':'off route','reasoning_content_compat':'off'},
        {'id':'opaque-auto','upstream_model':'opaque-default','label':'deepseek display only'},
    ]
    result = client.patch('/v1/settings', json={'upstreams':[{'id':'compat','name':'Compat',
        'base_url':'https://synthetic.invalid/v1','protocol':'openai','models':routes}],
        'assignments':{'chat':'opaque-auto'}})
    assert result.is_success, result.text
    return routes


def mock_reasoning_upstream(monkeypatch, captured, *, stream=False, responses=None, require_reasoning=False):
    original_client = httpx.AsyncClient
    def handler(request):
        payload = json.loads(request.content)
        captured.append(payload)
        if require_reasoning and any(m.get('role')=='assistant' and m.get('tool_calls')
                and ('reasoning_content' not in m or m['reasoning_content'] is None) for m in payload['messages']):
            return httpx.Response(400,json={'error':{'message':'synthetic missing reasoning_content'}})
        message = (responses[len(captured)-1] if responses else {'role':'assistant','content':'synthetic answer'})
        if stream:
            delta = json.loads(json.dumps(message))
            for index, call in enumerate(delta.get('tool_calls', [])):
                call['index'] = index
            event = {'choices':[{'index':0,'delta':delta,'finish_reason':'tool_calls' if delta.get('tool_calls') else 'stop'}]}
            return httpx.Response(200, headers={'content-type':'text/event-stream'},
                text='data: '+json.dumps(event)+'\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={'choices':[{'index':0,'message':message}]})
    monkeypatch.setattr('serein.model_runtime.httpx.AsyncClient',
        lambda **options: original_client(transport=httpx.MockTransport(handler), **options))


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('tools_state', ['omitted','empty','present'])
@pytest.mark.parametrize('reasoning', ['MISSING',None,'','original reasoning'])
@pytest.mark.parametrize('route_index', range(4))
def test_chat_entrypoint_reasoning_compat_routes_and_history_matrix(deployment, monkeypatch, stream, tools_state, reasoning, route_index):
    _, client = deployment
    route = configure_reasoning_routes(client)[route_index]
    assistant = reasoning_tool_message('call-synthetic')
    if reasoning != 'MISSING':
        assistant['reasoning_content'] = reasoning
    body = {'model':'Compat/'+route['label'], 'messages':[{'role':'user','content':'synthetic'}, assistant,
        {'role':'tool','tool_call_id':'call-synthetic','content':'synthetic result'}],
        'stream':stream,'max_tokens':37,'temperature':0.23,'thinking':{'type':'disabled'},
        # A client-echoed option cannot override the selected local model policy.
        'reasoning_content_compat':'off' if route_index in (0,1) else 'on'}
    if tools_state != 'omitted':
        body['tools'] = [] if tools_state == 'empty' else [{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]
    before = json.loads(json.dumps(body))
    captured = []
    mock_reasoning_upstream(monkeypatch, captured, stream=stream)
    response = client.post('/v1/chat/completions', json=body)
    assert response.status_code == 200, response.text
    assert body == before
    assert len(captured) == 1
    forwarded = captured[0]
    assert forwarded['model'] == route['upstream_model']
    assert forwarded['max_tokens'] == 37 and forwarded['temperature'] == 0.23
    assert forwarded['thinking'] == {'type':'disabled'}
    assert 'reasoning_content_compat' not in forwarded
    actual = next(message for message in forwarded['messages'] if message['role']=='assistant')
    if route_index in (0,1) and reasoning in ('MISSING',None):
        assert actual['reasoning_content'] == ''
    elif reasoning == 'MISSING':
        assert 'reasoning_content' not in actual
    else:
        assert actual['reasoning_content'] == reasoning
    if stream:
        assert response.text.count('synthetic answer') == 1 and '[DONE]' in response.text


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('policy', ['on','off'])
def test_chat_entrypoint_recovers_real_reasoning_before_optional_empty_fallback(deployment, monkeypatch, stream, policy):
    _, client = deployment
    routes = configure_reasoning_routes(client)
    route = routes[1 if policy=='on' else 2]
    captured = []
    first = reasoning_tool_message('call-original', 'real cached reasoning')
    mock_reasoning_upstream(monkeypatch,captured,stream=stream,responses=[first,{'role':'assistant','content':'finished'}])
    body = {'model':'Compat/'+route['label'],'stream':stream,'messages':[{'role':'user','content':'synthetic'}],
        'tools':[{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]}
    response = client.post('/v1/chat/completions',headers={'X-Serein-Window-ID':'same-window'},json=body)
    assert response.status_code == 200 and 'real cached reasoning' in response.text
    body.pop('tools')
    body['messages'].extend([reasoning_tool_message('call-original'),{'role':'tool','tool_call_id':'call-original','content':'result'}])
    response = client.post('/v1/chat/completions',headers={'X-Serein-Window-ID':'same-window'},json=body)
    assert response.status_code == 200
    restored = next(message for message in captured[-1]['messages'] if message['role']=='assistant')
    assert restored['reasoning_content'] == 'real cached reasoning'


def test_reasoning_compat_pure_chat_and_non_openai_never_inject():
    from serein.model_runtime import deepseek_tool_reasoning_compat
    for protocol in ('openai','anthropic'):
        payload = {'messages':[{'role':'user','content':'hello'},{'role':'assistant','content':'hi'}]}
        if protocol == 'anthropic':
            payload['messages'].append(reasoning_tool_message('call-a'))
            payload['tools'] = [{'type':'function','function':{'name':'lookup'}}]
        result,count = deepseek_tool_reasoning_compat({'model':'deepseek-test','protocol':protocol,'reasoning_content_compat':'on'},payload)
        assert result is payload and count == 0


def test_reasoning_compat_settings_validation_import_export_and_legacy_grouping(deployment):
    from serein.deployment import grouped_upstreams, save_settings
    settings,client = deployment
    routes = configure_reasoning_routes(client)
    result = client.get('/v1/settings').json()
    exported = result['upstreams'][0]
    assert exported['models'][1]['reasoning_content_compat'] == 'on'
    assert exported['models'][2]['reasoning_content_compat'] == 'off'
    assert task_model(settings.database,'chat',requested='Compat/on route')['reasoning_content_compat']=='on'
    template = {'gateway':{'upstreams':[exported]}}
    template['gateway']['upstreams'][0].pop('api_key_configured',None)
    imported = client.post('/v1/settings/upstreams-template',json={'template':json.dumps(template)})
    assert imported.status_code == 200, imported.text
    assert imported.json()['upstreams'][0]['models'][1]['reasoning_content_compat']=='on'
    for invalid in (True,False,None,'enabled',1):
        bad = {**exported,'models':[{**routes[1],'reasoning_content_compat':invalid}]}
        bad.pop('api_key_configured',None)
        assert client.patch('/v1/settings',json={'upstreams':[bad]}).status_code==422
        with pytest.raises(ValueError,match='reasoning content compatibility'):
            save_settings(settings.database,{'upstreams':[bad],'assignments':{'chat':'opaque-on'}})
    legacy = {'upstreams':[],'models':[{'id':'a','label':'A','model':'opaque','base_url':'https://synthetic.invalid',
        'protocol':'openai','api_key':'','reasoning_content_compat':'on'},
        {'id':'b','label':'B','model':'opaque-2','base_url':'https://synthetic.invalid',
        'protocol':'openai','api_key':'','reasoning_content_compat':'off'}]}
    groups = grouped_upstreams(legacy)
    assert len(groups)==1
    assert 'reasoning_content_compat' not in groups[0]
    assert [item['reasoning_content_compat'] for item in groups[0]['models']]==['on','off']


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('tools_state', ['omitted','empty','present'])
def test_chat_entrypoint_missing_reasoning_no_longer_becomes_upstream_502(deployment, monkeypatch, stream, tools_state):
    _, client = deployment
    routes = configure_reasoning_routes(client)
    captured = []
    mock_reasoning_upstream(monkeypatch,captured,stream=stream,require_reasoning=True)
    body = {'model':'Compat/'+routes[0]['label'],'stream':stream,'messages':[{'role':'user','content':'synthetic'},
        reasoning_tool_message('synthetic-call'),{'role':'tool','tool_call_id':'synthetic-call','content':'result'}]}
    if tools_state!='omitted':
        body['tools']=[] if tools_state=='empty' else [{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}]
    response=client.post('/v1/chat/completions',json=body)
    assert response.status_code==200,response.text
    assert captured[-1]['messages'][1]['reasoning_content']==''
    # Explicit off retains the existing provider rejection, rather than secretly
    # injecting a field or silently retrying/altering the upstream request.
    body['model']='Compat/'+routes[2]['label']
    response=client.post('/v1/chat/completions',json=body)
    assert response.status_code==400,response.text
    assert response.json()['detail']['code']=='upstream_invalid_request'
    assert response.json()['detail']['upstream_status']==400
    assert 'synthetic missing reasoning_content' not in response.text
    assert 'reasoning_content' not in captured[-1]['messages'][1]


def test_prepared_route_editor_after_startup(deployment, monkeypatch):
    from serein.compat.publication import recall_policy_data
    from serein.configured_models import effective_settings

    settings, client = deployment
    endpoint = '/api/semantic-recall/routes'
    assert client.get(endpoint).status_code == 404
    assert configure(client).is_success
    assert client.patch('/v1/settings', json={
        'assignments': {'embedding': 'model-a', 'reranker': 'model-a'}}).is_success

    original = httpx.Client
    calls = []
    def embed(request):
        calls.append(request.url.path)
        inputs = json.loads(request.content)['input']
        return httpx.Response(200, json={'model': 'synthetic-model', 'data': [
            {'index': i, 'embedding': [1., 0., 0., 0.]}
            for i in range(len(inputs) if isinstance(inputs, list) else 1)]})

    monkeypatch.setattr(httpx, 'Client',
        lambda **options: original(transport=httpx.MockTransport(embed), **options))
    assert client.post('/v1/settings/prepare-memory').is_success
    effective = effective_settings(settings)
    prepared_path = Path(effective.recall['routing_file'])
    original_routes = prepared_path.read_bytes()
    calls.clear()
    prepared_path.write_text('{', 'utf-8')
    assert client.get(endpoint).status_code == 409
    assert not calls
    prepared_path.write_bytes(original_routes)
    response = client.get(endpoint)
    assert response.is_success, response.text
    data = response.json()
    assert data['source_kind'] == 'prepared'
    assert data['index_ready'] and data['boundary_index_ready']
    assert {'typical', 'boundary'} == {u['role'] for r in data['routes'] for u in r['utterances']}
    assert all('{ai_name}' not in u['text'] for r in data['routes'] for u in r['utterances'])
    assert not calls and not list(settings.database.parent.rglob('active.json'))
    assert recall_policy_data(effective)[0] is None

    routes = data['routes']
    routes[1]['threshold'] = .71
    publish = {'routes': routes, 'expected_dataset_version': data['dataset_version']}
    assert client.post(endpoint + '/publish', json=publish).status_code == 400
    assert not calls and not list(settings.database.parent.rglob('active.json'))
    publish['confirm'] = 'PUBLISH_SEMANTIC_ROUTES'
    response = client.post(endpoint + '/publish', json=publish)
    assert response.is_success, response.text
    assert calls
    assert response.json()['dataset_version'] == data['dataset_version'] + 1
    assert client.get(endpoint).json()['source_kind'] == 'published'
    assert client.post(endpoint + '/publish', json=publish).status_code == 409
    publish['expected_dataset_version'] += 1
    assert client.post(endpoint + '/publish', json=publish).is_success
    published, _ = recall_policy_data(effective_settings(settings))
    assert published['policy'] == json.loads(original_routes)['policy']
    assert published['routes'][0]['threshold'] == .71
    assert prepared_path.read_bytes() == original_routes


def test_reranker_endpoint_override_is_saved_used_and_clearable(deployment):
    from serein.adapters.reranker import RerankerClient
    from serein.configured_models import effective_settings

    settings, client = deployment
    base = 'https://rerank.invalid/compatible-api/v1'
    endpoint = base + '/reranks'
    route = {'id': 'r', 'upstream_model': 'qwen3-rerank'}
    upstream = {'id': 'provider', 'name': 'Provider', 'base_url': base, 'api_key': 'dummy',
                'models': [route, {'id': 'chat', 'upstream_model': 'synthetic-chat'}]}
    saved = client.patch('/v1/settings', json={'upstreams': [upstream],
                                              'assignments': {'reranker': 'r', 'chat': 'chat'}})
    assert saved.is_success, saved.text
    assert effective_settings(settings).reranker['endpoint'] == base + '/rerank'

    route['reranker_endpoint'] = endpoint
    saved = client.patch('/v1/settings', json={'upstreams': [upstream]})
    assert saved.is_success, saved.text
    assert client.get('/v1/settings').json()['upstreams'][0]['models'][0]['reranker_endpoint'] == endpoint
    assert task_model(settings.database, 'chat')['base_url'] == base

    def handler(request):
        assert str(request.url) == endpoint
        assert request.headers['Authorization'] == 'Bearer dummy'
        assert json.loads(request.content)['model'] == 'qwen3-rerank'
        return httpx.Response(200, json={'results': [{'index': 0, 'relevance_score': .9}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as upstream_client:
        rank = RerankerClient(**effective_settings(settings).reranker)
        assert rank('synthetic query', [{'ref': 'event:1', 'title': 'test', 'body': 'synthetic text'}],
                    client=upstream_client) == {'event:1': .9}

    route['reranker_endpoint'] = 'https://unrelated.invalid/v1/reranks'
    assert not client.patch('/v1/settings', json={'upstreams': [upstream]}).is_success
    assert effective_settings(settings).reranker['endpoint'] == endpoint

    route['reranker_endpoint'] = ''
    assert client.patch('/v1/settings', json={'upstreams': [upstream]}).is_success
    assert effective_settings(settings).reranker['endpoint'] == base + '/rerank'
