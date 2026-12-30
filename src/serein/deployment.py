"""Instance settings, stored with the instance database and never in source exports."""

import json
import math
import os
from copy import deepcopy
from urllib.parse import urlsplit
from uuid import uuid4, uuid5, NAMESPACE_URL
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .core.store import Store, encode, Conflict, now

DEFAULT_IDENTITY = {'user_name': 'User', 'ai_name': 'AI'}
DEFAULT_UPSTREAM = {'base_url': '', 'model': '', 'writer_model': '', 'api_key': '',
                    'writer_enabled': False, 'memory_enabled': False, 'operit_enabled': True,
                    'context_trim_enabled': False, 'context_keep_turns': 20}
DEFAULT_FEATURES = {'memos':False, 'persona':False, 'anti_retreat':False, 'window_shadows':False, 'association':False, 'write_context':False, 'relations_auto_accept':False, 'resume':False, 'originals':False, 'favorites':False, 'narrative_tools':False, 'narrative_nightly_organize':False, 'event_to_scene':False, 'current_time':False, 'image_transcription_async':False, 'image_eyes':False}
DEFAULT_FEATURES.update(dream_read=False, dream_morning=False, memory_candidates=False, pipeline_agent=False)
DEFAULT_CLOCK = {'timezone':'Asia/Shanghai'}
DEFAULT_RESUME = {'mode':'command', 'command_enabled':True, 'mcp_enabled':False, 'latest_shadow':True, 'recent_events':True, 'recent_scenes':False, 'favorite_scenes':True, 'selected_memories':False, 'selected_ids':[],
                  'recent_event_limit':10, 'recent_scene_limit':10, 'recent_originals':False, 'recent_original_limit':20, 'pending_originals':True}
DEFAULT_DOMAINS = [
    {'key':'relationship','label':'关系','description':'身份、称呼、承诺、边界与沟通方式','policy':'normal'},
    {'key':'intimacy','label':'亲密','description':'身体、欲望与具身互动','policy':'normal'},
    {'key':'inner','label':'内在','description':'内心、情绪、自省与成长','policy':'normal'},
    {'key':'life','label':'生活','description':'日常、兴趣、工作与生活经历','policy':'normal'},
    {'key':'tech','label':'技术','description':'技术、代码、系统与工程','policy':'normal'},
    {'key':'project','label':'项目','description':'持续推进的项目、计划与协作','policy':'normal'},
    {'key':'general','label':'通用','description':'其他无法归入上述主域的经历','policy':'normal'},
]
TASKS = ('chat', 'writer', 'embedding', 'reranker', 'relations', 'dreams', 'narrative_scout', 'event_pipeline',
         'persona', 'anti_retreat', 'track_router', 'image_transcription', 'event_curator', 'event_writer', 'operit_tagging', 'arc_linker')
TASK_LABELS = {'chat':'聊天', 'writer':'Narrative Writer', 'embedding':'Embedding', 'reranker':'Reranker',
               'relations':'Scene 关系', 'dreams':'梦境', 'narrative_scout':'叙事卷找材料', 'event_pipeline':'Event 整理',
               'persona':'心绪/防撤退', 'track_router':'原话 · 归线', 'image_transcription':'图片转录 / 眼睛',
               'event_curator':'原话 · 切分', 'event_writer':'原话 · Event 写作', 'operit_tagging':'打标', 'arc_linker':'Event · Arc 归档'}


def read_from_store(store):
    row = store.conn.execute("SELECT value_json FROM background_state WHERE name='deployment_settings'").fetchone()
    saved = json.loads(row[0]) if row else {}
    saved_features = saved.get('features', {})
    features = {key:saved_features.get(key, value) for key,value in DEFAULT_FEATURES.items()}
    # Preserve the old synchronous behavior as the new Eyes mode until the
    # instance next saves its settings.
    if ('image_transcription_async' not in saved_features and 'image_eyes' not in saved_features
            and saved_features.get('image_transcription')):
        features['image_eyes'] = True
    # Old instances keep their selected entry point; explicit switches take precedence.
    saved_resume = saved.get('resume', {})
    resume = {key:saved_resume.get(key, value) for key,value in DEFAULT_RESUME.items()}
    for entry in ('command', 'mcp'):
        resume[entry + '_enabled'] = saved_resume.get(entry + '_enabled', saved_resume.get('mode', 'command') == entry)
    legacy_mode = 'legacy' if any(saved.get('assignments', {}).get(role) for role in ('track_router','event_curator','event_writer')) else 'agent'
    return {'settings_version':saved.get('settings_version',0), 'identity': {**DEFAULT_IDENTITY, **saved.get('identity', {})},
            'upstream': {**DEFAULT_UPSTREAM, **saved.get('upstream', {})},
            # Retired feature keys in an older database must not revive removed tools.
            'features': features,
            'clock': {**DEFAULT_CLOCK, **saved.get('clock', {})},
            'recall': saved.get('recall', {}),
            'anthropic_task_max_tokens': {'operit_tagging':4096, 'relations':4096,
                                          **saved.get('anthropic_task_max_tokens', {})},
            'resume': resume,
            'models': saved.get('models', []), 'upstreams': saved.get('upstreams', []),
            'tagging': saved.get('tagging', {'domains': DEFAULT_DOMAINS}),
            'tagging_version': saved.get('tagging_version', 1),
            'dream': {'main_prompt':'', 'daily_probability':0.4, **saved.get('dream', {})},
            'pipeline': {'auto_enabled':True,'execution_mode':legacy_mode,'max_input_chars':40000,'max_prompt_chars':200000,'timeout_seconds':600,'event_writer_concurrency':1,'track_lookback_days':3,
                         'track_candidates_enabled':False,'track_direct_hours':12,'track_candidate_limit':8,'router_compact_cards':False,
                         'joint_review_enabled':False,'material_review_enabled':False,'round_gate_enabled':False,
                         'append_protected_enabled':False,'event_history_enabled':True,'file_continuation_enabled':False,'short_card_enabled':False,
                         **saved.get('pipeline',{}),'curator_summary_first':True},
            'assignments': {key:value for key,value in saved.get('assignments', {}).items() if key!='event_evidence'}}


def feature_enabled(database, name):
    return bool(read_settings(database)['features'].get(name,False))


def reranker_url(model):
    base = model['base_url']
    endpoint = model.get('reranker_endpoint')
    if not endpoint:
        return base + '/rerank'

    def origin(value):
        url = urlsplit(value)
        port = url.port if url.port is not None else (443 if url.scheme == 'https' else 80)
        return url.scheme, url.hostname, port

    # This request reuses the upstream's credentials. An override is a path
    # on that upstream, not permission to send its API key to another origin.
    url = urlsplit(endpoint)
    if (url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password
            or url.query or url.fragment or not url.path.strip('/') or origin(endpoint) != origin(base)):
        raise ValueError('Reranker 完整地址必须是同一上游的 HTTP(S) 接口，不含账号密码、查询参数或片段。')
    return endpoint


def grouped_upstreams(state):
    """Present legacy connections in the same editor without losing credentials."""
    groups = deepcopy(state['upstreams'])
    route_keys = ('id','label','dimension','query_instruction','document_instruction','tokenizer','reasoning_content_compat','reasoning_effort_conversion','reranker_endpoint')
    for model in state['models']:
        connection = {key:value for key,value in model.items() if key not in (*route_keys,'model')}
        group = next((item for item in groups if all(item.get(key, '') == connection.get(key, '')
                     for key in ('base_url','api_key','protocol','prompt_cache','prompt_cache_retention'))
                     and not item.get('api_key_env')), None)
        if group is None:
            host = urlsplit(model['base_url']).hostname or '上游'
            name = '硅基流动' if host in ('api.siliconflow.cn','api.siliconflow.com') else host
            existing = {item['name'] for item in groups}
            suffix = 2
            original = name
            while name in existing:
                name = f'{original} ({suffix})'; suffix += 1
            group = {**connection,'id':'legacy-upstream-'+uuid5(NAMESPACE_URL,model['id']).hex,'name':name,'models':[]}
            groups.append(group)
        group['models'].append({**{key:model[key] for key in route_keys if key in model},'upstream_model':model['model']})
    return groups


def client_model_id(model):
    return model['upstream_name'] + '/' + (str(model.get('label') or '').strip() or model['model'])


def chat_models(state):
    excluded = {state['assignments'].get(task) for task in ('embedding','reranker')}
    return [model for model in configured_models(state) if model['id'] not in excluded]


def configured_models(state):
    """Expand shared upstream credentials into routes, without changing aliases."""
    result = []
    for upstream in grouped_upstreams(state):
        connection = {key:value for key,value in upstream.items() if key not in ('models','id','name','default_model')}
        connection['api_key'] = upstream.get('api_key') or os.environ.get(upstream.get('api_key_env',''), '')
        entries = [({'id':item,'upstream_model':item} if isinstance(item,str) else item) for item in upstream['models']]
        default = upstream.get('default_model')
        if default and not any(item['id']==default for item in entries):
            entries.append({'id':default,'upstream_model':default})
        for entry in entries:
            result.append({**connection, **entry, 'model':entry['upstream_model'],
                           'label':entry.get('label') or entry['upstream_model'], 'upstream_name':upstream['name'],
                           **({'upstream_id':upstream.get('id')} if upstream.get('opencode_go_session') else {})})
    return result


def read_settings(database, *, public=False):
    with Store(database, read_only=True) as store:
        result = read_from_store(store)
    if public:
        result['upstreams'] = grouped_upstreams(result)
        result['models'] = []
        result['available_models'] = [{key:item.get(key) for key in ('id','label','model','protocol','upstream_name')}
                                      for item in configured_models(result)]
        upstream = result['upstream']
        upstream['api_key_configured'] = bool(upstream.pop('api_key'))
        for model in result['models']:
            model['api_key_configured'] = bool(model.pop('api_key', ''))
        for upstream in result['upstreams']:
            upstream['api_key_configured'] = bool(upstream.pop('api_key', '') or os.environ.get(upstream.get('api_key_env',''), ''))
    return result


def _merge_connection(previous, patch):
    merged = {**previous, **patch}
    if 'base_url' not in patch or patch['base_url'].rstrip('/') == previous.get('base_url', '').rstrip('/'):
        return merged
    # The editor sends the displayed environment variable back even when only the URL changed.
    old_env = previous.get('api_key_env')
    if old_env and merged.get('api_key_env') == old_env:
        merged.pop('api_key_env')
    if 'api_key' not in patch and (previous.get('api_key') or old_env):
        if not merged.get('api_key_env'):
            raise ValueError('上游地址已改变，请填写新地址的密钥、指定新的密钥环境变量或明确清除旧密钥后保存。')
        merged.pop('api_key', None)
    return merged


def save_settings(database, changes):
    changes=deepcopy(changes)
    resume_changes=changes.get('resume') or {}
    if 'mode' in resume_changes and resume_changes['mode'] not in ('command','mcp'):
        raise ValueError('Resume mode must be command or mcp')
    for entry in ('command', 'mcp'):
        key = entry + '_enabled'
        if key in resume_changes and type(resume_changes[key]) is not bool:
            raise ValueError('Resume entry switches must be booleans')
        # Legacy clients still select one entry point. Explicit new flags win.
        if 'mode' in resume_changes:
            resume_changes.setdefault(key, resume_changes['mode'] == entry)
    if resume_changes.get('recent_originals') is True:
        resume_changes['pending_originals']=False
    elif resume_changes.get('pending_originals') is True:
        resume_changes['recent_originals']=False
    with Store(database) as store, store.transaction(immediate=True):
        current = read_from_store(store)
        previous_auto_enabled = current['pipeline']['auto_enabled']
        stored=store.conn.execute("SELECT value_json FROM background_state WHERE name='deployment_settings'").fetchone()
        explicit_mode='execution_mode' in (json.loads(stored[0]).get('pipeline',{}) if stored else {}) or 'execution_mode' in changes.get('pipeline',{})
        if changes.get('expected_version') is not None and changes['expected_version'] != current['settings_version']:
            raise Conflict('设置已在其他页面更新，请刷新后重试')
        if changes.get('expected_tagging_version') is not None and changes['expected_tagging_version'] != current['tagging_version']:
            raise Conflict('domain_policy_publish_version_conflict')
        for section, values in changes.items():
            if section in ('expected_version', 'expected_tagging_version'):continue
            if section == 'tagging':
                tagging = deepcopy(current['tagging'])
                if 'domains' in values:
                    tagging['domains'] = values['domains']
                if 'policies' in values:
                    tagging['policies'] = {**tagging.get('policies', {}), **values['policies']}
                keys = {item['key'] for item in tagging['domains']}
                for kind, rules in (values.get('policies') or {}).items():
                    if kind not in ('event', 'scene') or not isinstance(rules, dict) or rules.keys() - keys:
                        raise ValueError('Invalid domain policy catalog')
                    if any(rule not in ('normal', 'explicit_only', 'excluded') for rule in rules.values()):
                        raise ValueError('Invalid domain policy')
                if 'policies' in tagging:
                    tagging['policies'] = {kind:{key:rule for key,rule in rules.items() if key in keys}
                                           for kind,rules in tagging['policies'].items()}
                if current['tagging'] != tagging:
                    current['tagging_version'] += 1
                current['tagging'] = tagging
            elif section == 'models':
                previous = {item['id']: item for item in current['models']}
                current['models'] = [_merge_connection(previous.get(item['id'], {}), item) for item in values]
            elif section == 'upstreams':
                groups = grouped_upstreams(read_from_store(store))
                by_id = {item['id']:item for item in groups if item.get('id')}
                claimed = {item['id'] for item in values if item.get('id')}
                by_name = {item['name']:item for item in groups if item.get('id') not in claimed}
                current['upstreams'] = [_merge_connection(by_id.get(item['id'], {}) if item.get('id')
                                                         else by_name.get(item['name'], {}), item) for item in values]
                for item in current['upstreams']:
                    item.setdefault('id', uuid4().hex)
            elif section == 'upstream':
                current['upstream'] = _merge_connection(current['upstream'], values)
            else:
                current[section].update(values)
        if current['features']['narrative_tools']:
            current['upstream']['writer_enabled'] = False
        for key in ('direct_threshold','body_candidate_threshold','cue_candidate_threshold'):
            threshold = current['recall'].get(key)
            if key in current['recall'] and (type(threshold) not in (int, float) or not math.isfinite(threshold) or not 0 <= threshold <= 1):
                raise ValueError('Recall threshold must be a finite number between 0 and 1')
        try:
            ZoneInfo(current['clock']['timezone'])
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            raise ValueError('Unknown time zone') from None
        from .recall.policy import RecallPolicy
        RecallPolicy.from_config(current['recall'])
        current['assignments'].pop('anti_retreat',None)
        current['assignments'].pop('event_evidence',None)
        if changes.get('features',{}).get('anti_retreat') is False:
            store.conn.execute("UPDATE background_state SET value_json=json_set(value_json,'$.pending',json('{}'),'$.token','','$.running_until',0) WHERE name LIKE 'anti_retreat:%'")
        catalog = configured_models(current)
        for item in catalog:
            if item.get('reranker_endpoint'):
                reranker_url(item)
        if any(item.get('reasoning_content_compat', 'auto') not in ('auto', 'on', 'off') for item in catalog):
            raise ValueError('Unknown reasoning content compatibility policy')
        if any(item.get('reasoning_effort_conversion', 'off') not in ('off', 'manual', 'proportional', 'adaptive') for item in catalog):
            raise ValueError('Unknown reasoning effort conversion mode')
        known = {item['id'] for item in catalog}
        if len(known) != len(catalog):
            raise ValueError('模型内部 ID 重复。不同上游使用同一模型时，请分别设置不同的 id，upstream_model 保留提供方的模型号。')
        public_names = [client_model_id(model) for model in chat_models(current)]
        if len(set(public_names)) != len(public_names):
            raise ValueError('模型显示名称重复。请区分上游名称，或给同一上游内的模型设置不同别名。')
        missing_tasks = [task for task, value in current['assignments'].items() if value and value not in known]
        if missing_tasks:
            names = '、'.join(TASK_LABELS.get(task, '其他功能') for task in missing_tasks)
            raise ValueError('以下功能绑定的模型不在新的模型列表中：' + names + '。请保留对应模型的内部 ID，或先更改这些功能的模型选择并保存。')
        image_features = current['features']['image_transcription_async'], current['features']['image_eyes']
        if all(image_features):
            raise ValueError('“异步图片转录”和“眼睛”只能开启一个')
        if any(image_features) and not current['assignments'].get('image_transcription'):
            raise ValueError('开启图片转录或“眼睛”前，请先选择图片转录模型')
        writer_concurrency=current['pipeline'].get('event_writer_concurrency',1)
        if type(writer_concurrency) is not int or not 1<=writer_concurrency<=8:
            raise ValueError('Event Writer concurrency must be an integer between 1 and 8')
        lookback_days=current['pipeline'].get('track_lookback_days',3)
        if type(lookback_days) is not int or not 1<=lookback_days<=365:
            raise ValueError('Track lookback must be an integer between 1 and 365 days')
        direct_hours=current['pipeline'].get('track_direct_hours',12)
        if type(direct_hours) is not int or direct_hours not in (12,24,48,72):
            raise ValueError('Track direct window must be 12, 24, 48 or 72 hours')
        candidate_limit=current['pipeline'].get('track_candidate_limit',8)
        if type(candidate_limit) is not int or not 1<=candidate_limit<=50:
            raise ValueError('Track candidate limit must be an integer between 1 and 50')
        for key in ('track_candidates_enabled','router_compact_cards','joint_review_enabled','material_review_enabled','round_gate_enabled','append_protected_enabled','curator_summary_first','event_history_enabled','file_continuation_enabled','short_card_enabled'):
            if type(current['pipeline'].get(key,False)) is not bool:
                raise ValueError(f'{key} must be a boolean')
        # Retain the legacy field for stored/frozen work; new batches always
        # start with saved Event prose and request old originals only as needed.
        current['pipeline']['curator_summary_first']=True
        mode=current['pipeline']['execution_mode']
        if mode not in ('legacy','api','agent'):raise ValueError('Unknown Event execution mode')
        if mode=='api':
            missing = [TASK_LABELS[role] for role in ('track_router','event_curator','event_writer')
                       if not current['assignments'].get(role)]
            if missing:
                raise ValueError('API 自动摘要需要选择模型：' + '、'.join(missing))
            for role in ('track_router','event_curator','event_writer'):
                model=next((item for item in catalog if item['id']==current['assignments'].get(role)),None)
                if not model.get('api_key') and urlsplit(model['base_url']).hostname not in ('localhost','127.0.0.1','::1'):
                    raise ValueError('API 自动摘要所选上游缺少访问密钥')
        if not previous_auto_enabled and current['pipeline']['auto_enabled']:
            _advance_pipeline_auto_boundary(store,current['settings_version']+1)
        current['settings_version'] += 1
        if not explicit_mode:current['pipeline'].pop('execution_mode',None)
        store.conn.execute("INSERT INTO background_state(name,value_json) VALUES ('deployment_settings',?) "
                           "ON CONFLICT(name) DO UPDATE SET value_json=excluded.value_json", (encode(current),))
    return read_settings(database, public=True)


def _advance_pipeline_auto_boundary(store, settings_version):
    """Start automatic Event work after the latest original present at enable time."""
    if not store.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_events'").fetchone():
        return
    store.conn.execute('CREATE TABLE IF NOT EXISTS raw_processing('
                       'raw_id INTEGER PRIMARY KEY,operation_id TEXT NOT NULL,outcome TEXT NOT NULL)')
    cursor=store.conn.execute('SELECT COALESCE(MAX(id),0) FROM raw_events').fetchone()[0]
    operation_id=f'pipeline:auto-enable:{settings_version}:{cursor}'
    inserted=store.conn.execute("INSERT OR IGNORE INTO raw_processing(raw_id,operation_id,outcome) "
        "SELECT id,?,'auto_boundary' FROM raw_events WHERE id<=?",(operation_id,cursor)).rowcount
    if store.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pipeline_batches'").fetchone():
        store.conn.execute("UPDATE pipeline_batches SET status='superseded_auto_boundary' WHERE status='pending'")
    state={'raw_id':cursor,'skipped_originals':inserted,'moved_at':now(),'settings_version':settings_version}
    store.conn.execute("INSERT INTO background_state(name,value_json) VALUES ('pipeline_auto_boundary',?) "
                       "ON CONFLICT(name) DO UPDATE SET value_json=excluded.value_json",(encode(state),))


def identity(database):
    return expanded_identity(read_settings(database)['identity'])


def expanded_identity(names):
    return {**names, 'user_display_name': names['user_name'], 'user_aliases': []}


def task_model(database, task, *, requested=''):
    return task_model_from_settings(read_settings(database), task, requested=requested)


def structured_task_model(state, task):
    """Opt in only the import tagger and Scene linker, even when a model is shared."""
    model = task_model_from_settings(state, task)
    if model and model.get('protocol') == 'anthropic':
        return {**model, 'anthropic_max_tokens': state['anthropic_task_max_tokens'][task]}
    return model


def task_model_from_settings(state, task, *, requested=''):
    if task == 'anti_retreat':task = 'persona'
    catalog = chat_models(state) if task == 'chat' else configured_models(state)
    if task == 'chat' and state['upstreams'] and not requested and not state['assignments'].get('chat'):
        if len(state['upstreams']) != 1 or state['models']:
            raise ValueError('Choose a model from /v1/models when multiple upstreams are configured')
        default = state['upstreams'][0].get('default_model')
        requested = default if any(item['id']==default for item in catalog) else (catalog[0]['id'] if catalog else '')
    key = requested or state['assignments'].get(task)
    if key:
        model = next((item for item in catalog if client_model_id(item) == key), None) if task == 'chat' else None
        model = model or next((item for item in catalog if item['id'] == key), None)
        if model is None:
            matches = [item for item in catalog if item['model'] == key]
            model = matches[0] if len(matches) == 1 else None
        if model is None:
            raise ValueError('The selected model is not configured')
        return model
    if task in ('chat', 'writer') and state['upstream']['base_url']:
        cfg = state['upstream']
        return {**cfg, 'model': (cfg['writer_model'] if task == 'writer' else '') or cfg['model'],
                'protocol': 'openai', 'prompt_cache': '', 'prompt_cache_retention': ''}
    return None
