import json
import httpx
import pytest
from fastapi.testclient import TestClient
from serein.api.http import create_app
from serein.bootstrap import initialize
from serein.config import Settings
from serein.deployment import task_model


@pytest.fixture
def deployment(tmp_path):
    settings=Settings(tmp_path/'memory.db',index=tmp_path/'index.db',writable=True)
    initialize(settings)
    client=TestClient(create_app(settings,token='synthetic',live=True),headers={'Authorization':'Bearer synthetic'})
    return settings,client


def upstreams():
    return [
        {'name':'provider-a','base_url':'https://a.example/v1','api_key':'synthetic-a-secret',
         'models':['chat-fast',{'id':'a-smart','upstream_model':'shared-model'}]},
        {'name':'provider-b','base_url':'https://b.example/v1','api_key_env':'SEREIN_TEST_PROVIDER_B',
         'protocol':'anthropic','prompt_cache':'anthropic_explicit','prompt_cache_retention':'1h',
         'models':[{'id':'b-smart','upstream_model':'shared-model'}]},
    ]


def test_aggregate_and_route_every_configured_upstream(deployment,monkeypatch):
    settings,client=deployment
    monkeypatch.setenv('SEREIN_TEST_PROVIDER_B','synthetic-b-secret')
    saved=client.patch('/v1/settings',json={'upstreams':upstreams()})
    assert saved.status_code==200,saved.text
    assert 'synthetic-a-secret' not in saved.text and 'synthetic-b-secret' not in saved.text
    assert all(item['api_key_configured'] for item in saved.json()['upstreams'])
    models=client.get('/v1/models').json()['data']
    assert [item['id'] for item in models]==['provider-a/chat-fast','provider-a/shared-model','provider-b/shared-model']
    assert [item['owned_by'] for item in models]==['provider-a','provider-a','provider-b']
    requests=[]
    original=httpx.AsyncClient
    def handle(request):
        body=json.loads(request.content);requests.append((request.url.host,body['model']))
        if request.url.host=='b.example':
            assert request.headers['x-api-key']=='synthetic-b-secret'
            assert request.url.path=='/v1/messages'
            return httpx.Response(200,json={'id':'native','content':[{'type':'text','text':'native answer'}],'stop_reason':'end_turn','usage':{}})
        assert request.headers['authorization']=='Bearer synthetic-a-secret'
        return httpx.Response(200,json={'choices':[{'message':{'role':'assistant','content':'answer'}}]})
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(handle),**kwargs))
    for model in ('provider-a/chat-fast','provider-a/shared-model','provider-b/shared-model'):
        result=client.post('/v1/chat/completions',json={'model':model,'messages':[{'role':'user','content':'hello'}]})
        assert result.status_code==200,result.text
    assert requests==[('a.example','chat-fast'),('a.example','shared-model'),('b.example','shared-model')]
    assert client.post('/v1/chat/completions',json={'messages':[{'role':'user','content':'hello'}]}).status_code==400
    assert client.post('/v1/chat/completions',json={'model':'shared-model','messages':[{'role':'user','content':'hello'}]}).status_code==400


def test_template_import_and_shared_task_choices(deployment):
    settings,client=deployment
    template='''gateway:
  upstreams:
    - name: local
      base_url: http://127.0.0.1:9999/v1
      default_model: assistant
      models:
        - id: assistant
          upstream_model: actual-assistant
        - local-embedding
'''
    result=client.post('/v1/settings/upstreams-template',json={'template':template})
    assert result.status_code==200,result.text
    assert result.headers['Cache-Control']=='no-store'
    assert [row['id'] for row in result.json()['available_models']]==['assistant','local-embedding']
    saved=client.patch('/v1/settings',json={'assignments':{task:'assistant' for task in ('writer','relations','dreams','narrative_scout','event_pipeline')}})
    assert saved.status_code==200
    assert task_model(settings.database,'chat')['model']=='actual-assistant'
    for task in ('writer','relations','dreams','narrative_scout','event_pipeline'):
        assert task_model(settings.database,task)['model']=='actual-assistant'
    from serein.compat.jobs import BackgroundJobs
    from serein.model_runtime import TaskClient
    assert isinstance(BackgroundJobs(settings,features={'dreams'}).dreams.client,TaskClient)


@pytest.mark.parametrize('code,reason', [(403,'index_configuration_or_contract_error'), (200,'embedding_invalid_response')])
def test_index_status_distinguishes_missing_selection_and_provider_response(deployment, monkeypatch, code, reason):
    _, client = deployment
    def status():
        return client.get('/v1/settings/index-status').json()

    calls = []
    def respond(self, request):
        calls.append(str(request.url))
        return httpx.Response(code, text='synthetic-private-body')
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', respond)
    assert client.post('/v1/settings/prepare-memory').status_code == 400
    state = status()
    assert state['reason'] == 'embedding_not_selected' and not calls
    assert client.post('/v1/settings/resume-index', json={'confirm':'RESUME_INDEX_EMBEDDING',
                       'recovery_token':state['recovery_token']}).status_code == 200
    assert client.patch('/v1/settings', json={'upstreams':upstreams(), 'assignments':{'embedding':'a-smart'}}).status_code == 200
    assert client.post('/v1/settings/prepare-memory').status_code == 400
    state = status()
    assert calls == ['https://a.example/v1/embeddings']
    assert state['reason'] == reason and state['status'] == 'paused'
    assert state.get('provider_http_status') == (403 if code == 403 else None)
    assert 'synthetic-private-body' not in json.dumps(state)


def test_stale_template_cannot_replace_newer_catalog(deployment):
    _, client = deployment
    original = client.get('/v1/settings').json()['settings_version']
    saved = client.patch('/v1/settings',json={'upstreams':upstreams()}).json()
    result = client.post('/v1/settings/upstreams-template',json={
        'template':'upstreams: []', 'expected_version':original})
    assert result.status_code == 400 and '设置已在其他页面更新' in result.json()['detail']
    current = client.get('/v1/settings').json()
    assert current['settings_version'] == saved['settings_version']
    assert current['upstreams'] == saved['upstreams']


def test_template_explains_url_and_binding_errors_separately(deployment):
    _, client = deployment
    def submit(url, models):
        template = {'gateway': {'upstreams': [{'name':'example', 'base_url':url, 'models':models}]}}
        return client.post('/v1/settings/upstreams-template', json={'template':json.dumps(template)})

    url = 'https://example.invalid/v1'
    invalid = submit('image[' + url + ']', ['one'])
    assert invalid.status_code == 400 and 'base_url' in invalid.json()['detail']
    assert url not in invalid.text
    assert submit(url, ['one']).status_code == 200
    assert client.patch('/v1/settings', json={'assignments':{'writer':'one'}}).status_code == 200
    missing = submit(url, ['two'])
    assert missing.status_code == 400 and 'Narrative Writer' in missing.json()['detail']
    assert client.get('/v1/settings').json()['assignments']['writer'] == 'one'


def test_upstream_keys_survive_save_and_alias_conflicts_are_atomic(deployment):
    settings,client=deployment
    client.patch('/v1/settings',json={'upstreams':upstreams()})
    public=client.get('/v1/settings').json()['upstreams']
    for item in public:item.pop('api_key_configured')
    public[0]['name']='renamed-provider'
    assert client.patch('/v1/settings',json={'upstreams':public}).status_code==200
    assert task_model(settings.database,'chat',requested='a-smart')['api_key']=='synthetic-a-secret'
    public[0]['api_key']='synthetic-replacement-secret'
    assert client.patch('/v1/settings',json={'upstreams':public}).status_code==200
    assert task_model(settings.database,'chat',requested='a-smart')['api_key']=='synthetic-replacement-secret'
    duplicate=[{**upstreams()[0],'models':['same']},{**upstreams()[1],'models':['same']}]
    assert client.patch('/v1/settings',json={'upstreams':duplicate}).status_code==400
    assert client.get('/v1/models').json()['data'][0]['id']=='renamed-provider/chat-fast'
    public[0]['api_key']=''
    assert client.patch('/v1/settings',json={'upstreams':public}).status_code==200
    assert task_model(settings.database,'chat',requested='a-smart')['api_key']==''
    invalid=client.post('/v1/settings/upstreams-template',json={'template':'gateway: {upstreams: [{api_key: never-echo-this-secret}]}'})
    assert invalid.status_code==400 and 'never-echo-this-secret' not in invalid.text


def test_replace_catalog_and_all_task_models_atomically(deployment):
    settings,client=deployment
    roles=('writer','persona','dreams','relations','narrative_scout','operit_tagging','arc_linker',
           'image_transcription','track_router','event_curator','event_writer')
    catalog=[{'id':'provider','name':'Synthetic','base_url':'https://synthetic.invalid/v1',
              'api_key':'synthetic-secret','models':['old-model','embedding','reranker']}]
    initial=client.patch('/v1/settings',json={'upstreams':catalog,'assignments':{
        **{role:'old-model' for role in roles},'embedding':'embedding','reranker':'reranker'},
        'pipeline':{'execution_mode':'api'},'features':{'image_eyes':True}})
    initial.raise_for_status()
    public=initial.json()
    replacement=public['upstreams']
    for upstream in replacement:upstream.pop('api_key_configured',None)
    replacement[0]['models']=['new-model','embedding','reranker']
    # An old client that omits the summary assignments gets actionable task names,
    # and the rejected request must leave both catalog and settings version intact.
    failed=client.patch('/v1/settings',json={'expected_version':public['settings_version'],
        'models':[],'upstreams':replacement,'assignments':{'writer':'new-model'}})
    assert failed.status_code==400,failed.text
    for label in ('图片转录 / 眼睛','原话 · 归线','原话 · 切分','原话 · Event 写作'):
        assert label in failed.json()['detail']
    assert 'synthetic-secret' not in failed.text
    assert client.get('/v1/settings').json()['settings_version']==public['settings_version']
    assert task_model(settings.database,'track_router')['model']=='old-model'
    saved=client.patch('/v1/settings',json={'expected_version':public['settings_version'],
        'models':[],'upstreams':replacement,'assignments':{role:'new-model' for role in roles}})
    saved.raise_for_status()
    for role in roles:
        model=task_model(settings.database,role)
        assert model['model']=='new-model'
        assert model['api_key']=='synthetic-secret'
    assert task_model(settings.database,'embedding')['model']=='embedding'
    assert task_model(settings.database,'reranker')['model']=='reranker'
    assert 'synthetic-secret' not in saved.text


def test_streaming_routes_alias_to_its_upstream(deployment,monkeypatch):
    settings,client=deployment
    client.patch('/v1/settings',json={'upstreams':upstreams()})
    original=httpx.AsyncClient
    def handle(request):
        assert request.url.host=='a.example'
        assert json.loads(request.content)['model']=='shared-model'
        return httpx.Response(200,headers={'content-type':'text/event-stream'},
            text='data: {"choices":[{"index":0,"delta":{"content":"stream answer"}}]}\n\ndata: [DONE]\n\n')
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(handle),**kwargs))
    result=client.post('/v1/chat/completions',json={'model':'a-smart','stream':True,'messages':[{'role':'user','content':'hello'}]})
    assert result.status_code==200 and 'stream answer' in result.text and '[DONE]' in result.text


def test_display_names_hide_internal_ids_and_auxiliary_models(deployment):
    settings,client=deployment
    rows=[{'id':'uuid-chat','upstream_model':'actual-chat','label':'聊天'},
          {'id':'uuid-embed','upstream_model':'actual-embedding'},
          {'id':'uuid-rerank','upstream_model':'actual-reranker'},
          {'id':'uuid-other','upstream_model':'another-chat','label':''}]
    client.patch('/v1/settings',json={'upstreams':[{'name':'Provider','base_url':'https://provider.example/v1','models':rows}],
         'assignments':{'embedding':'uuid-embed','reranker':'uuid-rerank'}}).raise_for_status()
    assert [m['id'] for m in client.get('/v1/models').json()['data']]==['Provider/聊天','Provider/another-chat']
    assert task_model(settings.database,'chat',requested='Provider/聊天')['model']=='actual-chat'
    assert task_model(settings.database,'chat',requested='uuid-chat')['model']=='actual-chat'
    assert task_model(settings.database,'embedding')['model']=='actual-embedding'
    with pytest.raises(ValueError):task_model(settings.database,'chat',requested='uuid-embed')
    client.patch('/v1/settings',json={'assignments':{'embedding':'uuid-other','reranker':''}}).raise_for_status()
    assert [m['id'] for m in client.get('/v1/models').json()['data']]==['Provider/聊天','Provider/actual-embedding','Provider/actual-reranker']


def test_legacy_models_share_upstream_editor_and_keep_credentials(deployment):
    from serein.deployment import read_settings
    settings,client=deployment
    models=[{'id':key,'model':model,'label':label,'base_url':'https://provider.example/v1',
             'api_key':'synthetic-key'} for key,model,label in [('old-chat','chat-model','Chat'),('old-embed','embed-model','Embedding')]]
    client.patch('/v1/settings',json={'models':models,'assignments':{'writer':'old-chat','embedding':'old-embed'}}).raise_for_status()
    raw=read_settings(settings.database)
    page=client.get('/v1/settings').json()
    assert page['models']==[] and len(page['upstreams'])==1
    assert len(page['upstreams'][0]['models'])==2 and 'synthetic-key' not in json.dumps(page)
    assert read_settings(settings.database)==raw, 'Reading the editor must not migrate storage'
    groups=page['upstreams']
    for group in groups:group.pop('api_key_configured')
    groups[0]['name']='Named Provider'
    client.patch('/v1/settings',json={'models':[],'upstreams':groups}).raise_for_status()
    assert read_settings(settings.database)['models']==[]
    assert task_model(settings.database,'embedding')['api_key']=='synthetic-key'
    assert task_model(settings.database,'writer')['id']=='old-chat'
    assert client.get('/v1/models').json()['data'][0]['id']=='Named Provider/Chat'


def test_matching_upstream_id_has_priority_over_another_providers_name(deployment):
    settings, client = deployment
    rows = [{'id':uid,'name':name,'api_key':key,'models':[model],'base_url':'https://example.invalid/v1'}
            for uid,name,key,model in [('first','Alpha','synthetic-a','a'),('second','first','synthetic-b','b')]]
    client.patch('/v1/settings',json={'upstreams':rows}).raise_for_status()
    for row in rows:row.pop('api_key')
    client.patch('/v1/settings',json={'upstreams':rows}).raise_for_status()
    assert task_model(settings.database,'chat',requested='a')['api_key'] == 'synthetic-a'
    assert task_model(settings.database,'chat',requested='b')['api_key'] == 'synthetic-b'
    rows[0]['id']='brand-new'
    rows[1].pop('id')
    client.patch('/v1/settings',json={'upstreams':rows}).raise_for_status()
    assert task_model(settings.database,'chat',requested='a')['api_key'] == ''
    assert task_model(settings.database,'chat',requested='b')['api_key'] == 'synthetic-b'
    # Renaming an existing upstream by ID frees its old name for a new, unrelated entry.
    renamed = {**rows[1], 'id':'second', 'name':'Beta'}
    fresh = {**rows[1], 'models':['fresh']}
    saved = client.patch('/v1/settings',json={'upstreams':[fresh,renamed]}).json()
    assert len({entry['id'] for entry in saved['upstreams']}) == 2
    assert task_model(settings.database,'chat',requested='fresh')['api_key'] == ''
    assert task_model(settings.database,'chat',requested='b')['api_key'] == 'synthetic-b'


@pytest.mark.parametrize('env_key', [False, True])
def test_changed_endpoint_requires_its_own_credential(deployment, monkeypatch, env_key):
    settings, client = deployment
    monkeypatch.setenv('SEREIN_TEST_OLD_KEY', 'synthetic-old')
    entry = {'name':'example', 'base_url':'https://a.example/v1', 'models':['chat']}
    entry.update({'api_key_env':'SEREIN_TEST_OLD_KEY'} if env_key else {'api_key':'synthetic-old'})
    saved = client.patch('/v1/settings', json={'upstreams':[entry]}).json()['upstreams'][0]
    saved.pop('api_key_configured')
    saved['base_url'] = 'https://b.example/v1'
    rejected = client.patch('/v1/settings',json={'upstreams':[saved]})
    assert rejected.status_code == 400 and 'synthetic-old' not in rejected.text
    assert task_model(settings.database,'chat')['base_url'] == entry['base_url']
    monkeypatch.setenv('SEREIN_TEST_NEW_KEY','synthetic-new')
    saved['api_key_env'] = 'SEREIN_TEST_NEW_KEY'
    client.patch('/v1/settings',json={'upstreams':[saved]}).raise_for_status()
    assert task_model(settings.database,'chat')['api_key'] == 'synthetic-new'
    saved.update(base_url='https://c.example/v1',api_key='')
    client.patch('/v1/settings',json={'upstreams':[saved]}).raise_for_status()
    assert task_model(settings.database,'chat')['api_key'] == ''


@pytest.mark.parametrize('section', ['upstream','models'])
def test_legacy_changed_endpoint_cannot_reuse_saved_key(deployment, section):
    _, client = deployment
    def patch(url, **options):
        entry = {'model':'one','base_url':url,**options}
        body = [dict(entry,id='one',label='One')] if section=='models' else entry
        return client.patch('/v1/settings',json={section:body})
    patch('https://a.example/v1',api_key='synthetic-old').raise_for_status()
    patch('https://a.example/v1/').raise_for_status()
    assert patch('https://b.example/v1').status_code == 400
    patch('https://b.example/v1',api_key='synthetic-new').raise_for_status()


def test_template_replaces_legacy_catalog_and_preserves_selected_model(deployment):
    settings, client = deployment
    model = {'id':'old', 'label':'Legacy', 'model':'old-model', 'base_url':'https://old.example/v1',
             'api_key':'synthetic-key'}
    client.patch('/v1/settings', json={'models':[model], 'assignments':{'writer':'old'}}).raise_for_status()
    group = client.get('/v1/settings').json()['upstreams'][0]
    group.pop('api_key_configured')
    def submit(groups):
        return client.post('/v1/settings/upstreams-template', json={'template':json.dumps({'upstreams':groups})})
    assert submit([]).status_code == 400
    submit([group]).raise_for_status()
    assert task_model(settings.database, 'writer')['api_key'] == 'synthetic-key'
    client.patch('/v1/settings', json={'assignments':{'writer':''}}).raise_for_status()
    submit([]).raise_for_status()
    assert client.get('/v1/settings').json()['available_models'] == []


def test_duplicate_display_names_are_rejected_and_distinct_secrets_not_merged(deployment):
    settings,client=deployment
    duplicate={'name':'Provider','base_url':'https://provider.example/v1','models':[
        {'id':'a','upstream_model':'one','label':'Same'},{'id':'b','upstream_model':'two','label':'Same'}]}
    assert client.patch('/v1/settings',json={'upstreams':[duplicate]}).status_code==400
    models=[{'id':key,'label':'Chat','model':'model','base_url':'https://provider.example/v1','api_key':secret}
            for key,secret in [('one','secret-one'),('two','secret-two')]]
    page=client.patch('/v1/settings',json={'models':models}).json()
    assert len(page['upstreams'])==2
    assert task_model(settings.database,'chat',requested='one')['api_key']=='secret-one'
    assert task_model(settings.database,'chat',requested='two')['api_key']=='secret-two'



def test_opencode_go_session_is_optional_and_scoped_to_stable_chat_windows(deployment, monkeypatch):
    _, client = deployment
    go = {'id':'go','name':'Go','base_url':'https://opencode.ai/inference/go/openai/v1',
          'opencode_go_session':True,'models':['go-model']}
    ordinary = {'name':'Other','base_url':'https://ordinary.invalid/v1','models':['ordinary-model']}
    client.patch('/v1/settings', json={'upstreams':[go,ordinary]}).raise_for_status()
    bad = client.patch('/v1/settings',json={'upstreams':[{**go,'base_url':'https://ordinary.invalid/v1'}]})
    assert bad.status_code == 422
    headers = []
    original = httpx.AsyncClient

    def upstream(request):
        headers.append(request.headers.get('x-opencode-session'))
        if json.loads(request.content).get('stream'):
            return httpx.Response(200, text='data: {"choices":[{"index":0,"delta":{"content":"reply"}}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={'choices':[{'message':{'role':'assistant','content':'reply'}}]})

    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs: original(transport=httpx.MockTransport(upstream),**kwargs))

    def chat(model, window='', stream=False):
        return client.post('/v1/chat/completions', headers={'X-Serein-Window-ID':window} if window else {},
                           json={'model':model,'messages':[{'role':'user','content':'hello'}],'stream':stream})

    chat('Go/go-model','first').raise_for_status()
    chat('Go/go-model','first',stream=True).raise_for_status()
    chat('Go/go-model','second').raise_for_status()
    chat('Go/go-model').raise_for_status()
    chat('Other/ordinary-model','first').raise_for_status()
    assert headers[0].startswith('ses_') and 'first' not in headers[0]
    assert headers[0] == headers[1] and headers[0] != headers[2]
    assert headers[3:] == [None,None]


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('mode', ['manual','proportional','adaptive'])
def test_reasoning_effort_mode_roundtrips_per_model(deployment, legacy, mode):
    settings, client = deployment
    routes = [{'id': 'manual', 'upstream_model': 'opaque-manual', 'reasoning_effort_conversion': mode},
              {'id': 'default', 'upstream_model': 'opaque-default'}]
    connection = {'base_url': 'https://synthetic.invalid/v1', 'protocol': 'anthropic'}
    patch = {'models': [{**connection, **{k:v for k,v in row.items() if k != 'upstream_model'},
                         'model': row['upstream_model'], 'label': row['id']} for row in routes]} if legacy else {
        'upstreams': [{**connection, 'id': 'u', 'name': 'Synthetic', 'models': routes}]}
    client.patch('/v1/settings', json=patch).raise_for_status()
    assert task_model(settings.database, 'chat', requested='manual')['reasoning_effort_conversion'] == mode
    # Use the public grouped editor receipt, then read through a fresh app to check canonical persistence.
    receipt = client.get('/v1/settings').json()
    assert [m['reasoning_effort_conversion'] for m in receipt['upstreams'][0]['models']] == [mode, 'off']
    for upstream in receipt['upstreams']:
        upstream.pop('api_key_configured', None)
    client.patch('/v1/settings', json={'models': [], 'upstreams': receipt['upstreams']}).raise_for_status()
    fresh = TestClient(create_app(settings, token='synthetic', live=True), headers={'Authorization':'Bearer synthetic'})
    assert [m['reasoning_effort_conversion'] for m in fresh.get('/v1/settings').json()['upstreams'][0]['models']] == [mode, 'off']


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('mode,options,expected', [
    ('proportional', {'reasoning_effort':'low'}, {'type':'enabled','budget_tokens':6553}),
    ('proportional', {'reasoning_effort':'medium'}, {'type':'enabled','budget_tokens':16384}),
    ('proportional', {'reasoning_effort':'high'}, {'type':'enabled','budget_tokens':26214}),
    ('proportional', {'reasoning_effort':'low','max_tokens':32000}, {'type':'enabled','budget_tokens':6400}),
    ('proportional', {'reasoning_effort':'low','max_tokens':None,'max_completion_tokens':2048}, {'type':'enabled','budget_tokens':1024}),
    ('proportional', {'reasoning_effort':'low','max_tokens':1024}, None),
    ('proportional', {'reasoning_effort':'high','thinking':{'type':'disabled'}}, {'type':'disabled'}),
    ('adaptive', {'reasoning_effort':'low','max_tokens':1024}, {'type':'adaptive'}),
    ('adaptive', {'reasoning_effort':'medium'}, {'type':'adaptive'}),
    ('adaptive', {'reasoning_effort':'high'}, {'type':'adaptive'}),
    ('adaptive', {'reasoning_effort':'low','output_config':{'effort':'high','format':{'type':'json_schema'}}}, {'type':'adaptive'}),
    ('adaptive', {'reasoning_effort':'low','thinking':{'type':'disabled'}}, {'type':'disabled'}),
    ('adaptive', {'reasoning_effort':'low','thinking':{'type':'enabled','budget_tokens':6553}}, {'type':'enabled','budget_tokens':6553}),
    ('adaptive', {'reasoning_effort':'low','tool_choice':'required'}, None),
    ('adaptive', {'reasoning_effort':'low','temperature':0.5}, None),
    ('adaptive', {'reasoning_effort':'unknown'}, None),
    (None, {'reasoning_effort':'low'}, None),
    ('off', {'reasoning_effort':'low'}, None),
    ('manual', {'reasoning_effort':'low'}, {'type':'enabled', 'budget_tokens':1024}),
    ('manual', {'reasoning_effort':'medium'}, {'type':'enabled', 'budget_tokens':4096}),
    ('manual', {'reasoning_effort':'high'}, {'type':'enabled', 'budget_tokens':8192}),
    ('manual', {'reasoning_effort':'low', 'thinking':{'type':'disabled'}}, {'type':'disabled'}),
    ('manual', {'reasoning_effort':'low', 'thinking':{'type':'enabled', 'budget_tokens':1536, 'display':'omitted'}},
               {'type':'enabled', 'budget_tokens':1536, 'display':'omitted'}),
    ('off', {'reasoning_effort':'low', 'thinking':{'type':'disabled'}}, {'type':'disabled'}),
    ('manual', {'reasoning_effort':'xhigh'}, None),
    ('manual', {'reasoning_effort':['low']}, None),
    ('manual', {}, None),
    ('manual', {'reasoning_effort':'low', 'max_tokens':1024}, None),
    ('manual', {'reasoning_effort':'low', 'max_tokens':1025}, {'type':'enabled', 'budget_tokens':1024}),
    ('manual', {'reasoning_effort':'high', 'max_tokens':4096}, None),
    ('manual', {'reasoning_effort':'low', 'max_tokens':None}, None),
    ('manual', {'reasoning_effort':'low', 'max_tokens':None, 'max_completion_tokens':2048},
               {'type':'enabled', 'budget_tokens':1024}),
    ('manual', {'reasoning_effort':'low', 'tool_choice':'required'}, None),
    ('manual', {'reasoning_effort':'low', 'tool_choice':{'type':'function', 'function':{'name':'lookup'}}}, None),
    ('manual', {'reasoning_effort':'low', 'temperature':0.7}, None),
    ('manual', {'reasoning_effort':'low', 'temperature':1}, {'type':'enabled', 'budget_tokens':1024}),
    ('manual', {'reasoning_effort':'low', 'top_p':0.9}, None),
    ('manual', {'reasoning_effort':'low', 'top_p':0.95}, {'type':'enabled', 'budget_tokens':1024}),
    ('manual', {'reasoning_effort':'low', 'top_k':10}, None),
])
def test_chat_effort_conversion_reaches_anthropic_http(deployment, monkeypatch, stream, mode, options, expected):
    from test_chat_image_transport import install_transport, reply
    _, client = deployment
    route = {'id':'alias', 'upstream_model':'opaque-haiku-alias'}
    if mode is not None:
        route['reasoning_effort_conversion'] = mode
    client.patch('/v1/settings', json={'upstreams':[{'name':'Synthetic', 'base_url':'https://synthetic.invalid/v1',
        'protocol':'anthropic', 'models':[route]}]}).raise_for_status()
    seen = []
    def handle(request):
        assert str(request.url) == 'https://synthetic.invalid/v1/messages'
        body = json.loads(request.content)
        seen.append(body)
        assert body['model'] == 'opaque-haiku-alias'
        assert body.get('thinking') == expected
        if expected == {'type':'adaptive'}:
            assert body['output_config'] == {'effort':options['reasoning_effort'], **options.get('output_config',{})}
        else:
            assert 'output_config' not in body
        assert body['max_tokens'] == (options.get('max_tokens') or options.get('max_completion_tokens') or
                                      (1024 if 'max_tokens' in options else 32768))
        for field in ('temperature', 'top_p'):
            if field in options:
                assert body[field] == options[field]
        if options.get('tool_choice') == 'required':
            assert body['tool_choice'] == {'type':'any'}
        elif isinstance(options.get('tool_choice'), dict):
            assert body['tool_choice'] == {'type':'tool', 'name':'lookup'}
        assert 'reasoning_effort' not in body and 'map_reasoning_effort' not in body
        return reply('anthropic', stream)
    install_transport(monkeypatch, handle)
    result = client.post('/v1/chat/completions', json={'model':'alias', 'stream':stream,
        'messages':[{'role':'user','content':'Synthetic question'}], 'max_tokens':32768,
        'tools':[{'type':'function','function':{'name':'lookup','parameters':{'type':'object'}}}], **options})
    assert result.status_code == 200, result.text
    assert 'Synthetic answer' in result.text and len(seen) == 1


def test_effort_conversion_stays_out_of_native_background_and_other_protocols(deployment, monkeypatch):
    import asyncio
    from test_chat_image_transport import install_transport, reply
    from serein.model_runtime import TaskClient
    settings, client = deployment
    client.patch('/v1/settings', json={'upstreams':[
        {'name':'Native', 'base_url':'https://native.invalid/v1', 'protocol':'anthropic',
         'models':[{'id':'native', 'upstream_model':'opaque-native', 'reasoning_effort_conversion':'manual'}]},
        {'name':'OpenAI', 'base_url':'https://openai.invalid/v1', 'protocol':'openai',
         'models':[{'id':'openai', 'upstream_model':'opaque-openai', 'reasoning_effort_conversion':'manual'}]}],
        'assignments':{'writer':'native'}, 'upstream':{'writer_enabled':True}}).raise_for_status()
    seen = []
    def handle(request):
        body = json.loads(request.content)
        seen.append((request.url.host, request.url.path, body))
        if request.url.path.endswith('/responses'):
            return httpx.Response(200, json={'id':'resp_synthetic', 'object':'response', 'status':'completed',
                'output':[{'type':'message','role':'assistant','content':[{'type':'output_text','text':'Synthetic answer'}]}]})
        text = '{"body":"Synthetic draft"}' if body.get('system', '').startswith('\nReturn only JSON') else 'Synthetic answer'
        return reply('anthropic' if request.url.host == 'native.invalid' else 'openai', False, text=text)
    install_transport(monkeypatch, handle)
    common = {'model':'native', 'messages':[{'role':'user','content':'Synthetic question'}],
              'max_tokens':32768, 'reasoning_effort':'low'}
    client.post('/anthropic/v1/messages', json=common).raise_for_status()
    assert seen[-1][1] == '/v1/messages' and 'thinking' not in seen[-1][2]
    explicit = {'type':'adaptive', 'display':'omitted'}
    client.post('/v1/messages', json={**common, 'thinking':explicit, 'output_config':{'effort':'high'}}).raise_for_status()
    assert seen[-1][2]['thinking'] == explicit and seen[-1][2]['output_config'] == {'effort':'high'}
    asyncio.run(TaskClient(settings.database, 'writer').create(**common))
    assert 'thinking' not in seen[-1][2]
    writer = client.post('/v1/models/writer', json={'prompt':'Synthetic material',
        'output_schema':{'type':'object','properties':{'body':{'type':'string'}},'required':['body']}})
    writer.raise_for_status()
    assert writer.json() == {'result':{'body':'Synthetic draft'}}
    assert 'thinking' not in seen[-1][2] and seen[-1][2]['max_tokens'] == 1024
    client.post('/v1/chat/completions', json={**common, 'model':'openai'}).raise_for_status()
    assert seen[-1][1] == '/v1/chat/completions' and seen[-1][2]['reasoning_effort'] == 'low'
    client.post('/v1/responses', json={'model':'openai','input':'Synthetic question',
                'reasoning':{'effort':'low'}, 'max_output_tokens':32768}).raise_for_status()
    assert seen[-1][1] == '/v1/responses' and seen[-1][2]['reasoning'] == {'effort':'low'}
    # An assistant prefill must keep working without inferred manual thinking.
    client.post('/v1/chat/completions', json={**common, 'messages':[*common['messages'],
                {'role':'assistant','content':'Synthetic prefill'}]}).raise_for_status()
    assert 'thinking' not in seen[-1][2]
