"""End-to-end synthetic recall with a real HTTP/MCP host and in-memory model doubles."""
from contextlib import asynccontextmanager, closing
from dataclasses import replace
import json
import math
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from serein.adapters.embedding import EmbeddingClient
from serein.adapters.reranker import RerankerClient, RerankerProviderError
from serein.api.http import create_app
from serein.config import Settings, load_settings
from serein.core import Store
from serein.recall.entities import rebuild_entities
from serein.recall.index import build_index
from serein.recall.service import Recall
from serein.tagging_entities import VERSION, snapshot, validate
from test_public_settings import configure


CHOICE = dict(endpoint='https://choices.invalid/rank', model='synthetic', api_key_env='TEST_CHOICE_KEY')
SEMANTIC = dict(method='semantic', min_cosine=.5)


def annotate(store, doc, name):
    materials, stamp = snapshot(store, doc)
    items, _ = validate([dict(name=name, type='place', supports=[
        dict(source_id=materials[0]['source_id'], quote=materials[0]['text'])])], materials)
    assert items
    store.revise(doc['id'], expected_revision=doc['revision'], title=doc['title'], body_md=doc['body_md'],
                 metadata={**doc['metadata'], 'entity_input_hash': stamp, 'entity_extraction_version': VERSION,
                           'tagged_entities': items})


@pytest.fixture
def models(monkeypatch, tmp_path):
    profile = dict(model='synthetic', provider_host='fixture.invalid', query_instruction='',
                   document_instruction='', max_chars=6000)
    state = SimpleNamespace(embedded=[], calls=[], requests=[], first='M2', second='NONE', use={},
                            task=.1, complement=.8, fail=False, route='recall', fallback=None)

    def embed(self, text, **kwargs):
        state.embedded.append(text)
        return dict(query=text, profile=profile, embedding=[1, 0])

    def standard(self, query, documents, **kwargs):
        state.calls.append(documents)
        if state.fallback:
            return state.fallback(documents)
        return {d['ref']: (.98 if d['ref'] == 'scene:b' else .8) for d in documents}

    def choice(url, *, json, **kwargs):
        assert url == CHOICE['endpoint']
        state.requests.append(json)
        if state.fail:
            raise httpx.ReadTimeout('sensitive provider diagnostic')
        options = json['questions']['best']['criteria']
        answers = {'purpose': {'probabilities': {'TASK': state.task}}, 'best': {'choice': state.first},
                   'focus': {'probabilities': {'LIFE': .10}}}
        for name in options:
            if name == 'NONE':
                continue
            answers['rate' + name] = {'probabilities': {'USE': state.use.get(name, .96)}}
            answers['pair' + name] = {'choice': state.second, 'probabilities': {state.second: state.complement}}
        return httpx.Response(200, json={'answers': answers}, request=httpx.Request('POST', url))

    def make(rows=None, prepare=None, **options):
        settings = Settings(tmp_path/'memory.db', tmp_path/'index.db', writable=True,
                            embedding={'endpoint': 'unused'},
                            reranker={'model': 'synthetic', 'endpoint': 'https://standard.invalid'},
                            recall={'routing_file': 'mock-routes', 'rerank_lookup': True,
                                    'choice_reranker': CHOICE, **options})
        rows = rows or [('a', 'event', .99, {}), ('b', 'scene', .8, {})]
        with Store(settings.database) as store:
            for name, kind, _, attrs in rows:
                store.create(name, kind, 'harbor ' + name,
                             'A harbor memory ' + name + ('\n## Comment\nhidden prose' if kind == 'scene' else ''),
                             **attrs)
                if name == 'b':
                    store.bind('b', store.add_source('ref/b', 'original source text'))
            if prepare:
                prepare(store)
        build_index(settings.database, settings.index)
        with closing(sqlite3.connect(settings.index)) as db, db:
            db.execute("INSERT INTO settings VALUES ('embedding_profile',?),('embedding_dimension','2')",
                       (json.dumps(profile),))
            for name, _, score, _ in rows:
                db.execute('INSERT INTO vectors VALUES (?,?,2)', (name, json.dumps([score, math.sqrt(1-score**2)])))
        return settings

    @asynccontextmanager
    async def no_workers(app):
        yield

    monkeypatch.setenv('TEST_CHOICE_KEY', 'synthetic-credential')
    monkeypatch.setattr('serein.lifecycle.lifespan', no_workers)
    # Modules imported by the host can retain class references after teardown.
    monkeypatch.setattr(EmbeddingClient, '__init__', lambda self, *args, **kwargs: None)
    monkeypatch.setattr(EmbeddingClient, 'query', embed)
    monkeypatch.setattr('serein.recall.routing.route_query', lambda *a, **kw: {'route': 'test', 'action': state.route})
    monkeypatch.setattr(RerankerClient, '__call__', standard)
    monkeypatch.setattr(httpx, 'post', choice)
    state.make = make
    return state


def host(settings):
    return TestClient(create_app(settings, token='synthetic', live=True),
                      headers={'Authorization': 'Bearer synthetic', 'Accept': 'application/json, text/event-stream'})


def mcp(client, **args):
    response = client.post('/serein/mcp', json={'jsonrpc': '2.0', 'method': 'tools/call', 'id': 1,
                           'params': {'name': 'recall_memory', 'arguments': {'query': 'harbor', **args}}})
    response.raise_for_status()
    result = response.json()['result']
    assert not result['isError']
    return result['content'][0]['text']


def auto(settings, query='harbor', **options):
    return Recall(settings).run(query, user_utterance=True, **SEMANTIC, **options)


def test_http_mcp_lookup_is_bounded_and_separate_from_automatic_selection(models):
    with host(models.make()) as client:
        # Even low scores can put a stronger explicit lookup hit first.
        models.fallback = lambda docs: {'event:a': .01, 'scene:b': .1}
        text = mcp(client, mode='lookup', method='semantic', limit=1)
        assert '[typed_memory ref=scene:b]' in text and 'event:a' not in text
        assert not models.requests and len(models.calls) == 1
        assert 'original source text' not in str(models.calls) and 'hidden prose' not in str(models.calls)
        assert 'original source text' not in text
        assert 'original source text' in mcp(client, mode='lookup', with_evidence=True)
        models.calls.clear()
        mcp(client, mode='lookup', method='lexical')
        mcp(client, mode='lookup', intent='timeline')
        mcp(client, mode='lookup', exclude_ids=['event:a'])
        assert not models.calls and not models.requests
        # Implicit direct MCP search is visibility-restricted even with a weak rerank score.
        assert '[typed_memory ref=scene:b]' in mcp(client)
        assert not models.requests


@pytest.mark.parametrize('failure', ['missing', 'invalid', 'timeout'])
def test_lookup_error_preserves_retrieval_order_and_access(models, failure):
    def broken(docs):
        if failure == 'timeout':
            raise RerankerProviderError('timeout', 'sensitive provider diagnostic')
        return {'event:a': .01} if failure == 'missing' else {'event:a': .01, 'scene:b': float('nan')}

    models.fallback = broken
    settings = models.make()
    result = Recall(settings).run('harbor', mode='lookup', **SEMANTIC)
    assert result['selected_refs'] == ['event:a', 'scene:b']
    assert result['lookup_rerank_error'] and 'sensitive provider' not in str(result)
    assert not models.requests


def test_hook_visible_ids_and_chat_receipts_are_distinct(models, monkeypatch):
    settings = models.make()
    captured = []

    async def complete(model, body, **kwargs):
        captured.append(body)
        return {'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]}

    monkeypatch.setattr('serein.api.chat.complete', complete)
    monkeypatch.setattr('serein.configured_models.memory_ready', lambda _: True)
    with host(settings) as client:
        configure(client).raise_for_status()
        for visible, expected in [([], ['scene:b']), (['scene:b', 'scene:b'], [])]:
            result = client.post('/api/hook/recall', json={'query': 'harbor', 'delivered_ids': visible}).json()
            assert result['recalled_ids'] == expected and not result['injected']
            assert result['debug']['typed_event_scene_live']['pre_cooldown_selected_refs'] == ['scene:b']
        assert client.get('/v1/host/deliveries').json()['items'] == []
        assert client.post('/api/hook/recall', json={'query': '   '}).status_code == 400
        body = {'messages': [{'role': 'user', 'content': 'harbor'}], 'serein': {'memory': True}}
        client.post('/v1/chat/completions', json=body).raise_for_status()
        client.post('/v1/chat/completions', json=body).raise_for_status()
        assert 'scene:b' in str(captured[0]) and 'scene:b' not in str(captured[1])
        observations = client.get('/api/gateway-injections').json()['items']
        assert observations[0]['payload']['injected_bucket_ids'] == []
        assert observations[1]['payload']['injected_bucket_ids'] == ['scene:b']
        assert observations[1]['payload']['recall_diagnostics']['surface_ranker'] == 'choice'
        assert 'synthetic-credential' not in str(observations)
        assert 'A harbor memory' not in str(observations)
    assert not models.calls and len(models.requests) == 4


@pytest.mark.parametrize('change, expected', [
    ({'first': 'NONE'}, []), ({'use': {'M2': .89}}, []), ({'task': .9}, []),
    ({'second': 'M1'}, ['scene:b', 'event:a']),
    ({'second': 'M1', 'complement': .49}, ['scene:b']),
    ({'second': 'M1', 'use': {'M1': .89}}, ['scene:b']),
])
def test_one_request_abstention_and_complement(models, change, expected):
    vars(models).update(change)
    result = auto(models.make())
    assert result['selected_refs'] == expected
    assert result['admission']['selected_refs'] == expected
    assert not models.calls and len(models.requests) == 1
    assert 'original source text' not in str(models.requests)
    assert 'hidden prose' not in str(models.requests)


def test_empty_and_skipped_queries_do_not_call_selection(models):
    settings = models.make()
    assert auto(settings, '   ')['status'] == 'empty_query' and not models.embedded
    models.route = 'skip'
    assert auto(settings)['status'] == 'skipped'
    assert not models.calls and not models.requests


@pytest.mark.parametrize('change', [{'fail': True}, {'first': 'M999'}, {'second': 'M2'}])
def test_provider_failures_or_duplicate_choices_fall_back_once(models, change):
    vars(models).update(change)
    result = auto(models.make())
    assert result['surface_ranker'] == 'fallback'
    assert result['selected_refs'] == ['scene:b', 'event:a']
    assert len(models.calls) == len(models.requests) == 1
    assert 'sensitive provider' not in str(result)


def test_compatibility_when_not_configured_or_no_key(models, monkeypatch):
    settings = models.make(rerank_lookup=False)
    monkeypatch.delenv('TEST_CHOICE_KEY')
    assert auto(settings)['selected_refs'] == ['scene:b', 'event:a']
    assert Recall(settings).run('harbor', mode='lookup', **SEMANTIC)['selected_refs'][0] == 'event:a'
    monkeypatch.setenv('TEST_CHOICE_KEY', 'fixture')
    without = replace(settings, recall={'routing_file': 'mock-routes'})
    assert auto(without)['selected_refs'] == ['scene:b', 'event:a']
    assert len(models.calls) == 2 and not models.requests


@pytest.mark.parametrize('budget', [6, 30])
def test_candidate_bounds_and_public_threshold(models, budget):
    settings = models.make([(f'id{i}', 'scene', .99-i*.001, {}) for i in range(100)],
                           direct_pool_limit=budget, direct_threshold=.99)
    result = auto(settings)
    assert not result['selected_refs']
    expected = min(20, budget)
    assert result['candidate_retrieval']['candidate_count'] == expected
    assert models.requests[0]['state'].count('Memory M') == expected
    result = Recall(settings).run('harbor', mode='lookup', limit=40, **SEMANTIC)
    assert len(models.calls[0]) == budget and len(result['selected_refs']) == 40


def test_automatic_respects_visibility_and_scoring_skips_archives(models):
    settings = models.make([('a', 'event', .99, {}), ('b', 'scene', .9, {}),
                            ('old', 'scene', .95, {'lifecycle': 'archived'}),
                            ('hidden', 'event', .97, {'manual_surface': False}),
                            ('masked', 'scene', .88, {'metadata': {'domain': 'masked'}}),
                            ('omitted', 'scene', .93, {}), ('deleted', 'scene', .89, {})],
                           domain_rules={'scene': {'masked': 'excluded'}})
    with Store(settings.database) as store:
        store.set_lifecycle('deleted', 'deleted')
    result = auto(settings, exclude_ids=['scene:omitted'])
    assert result['selected_refs'] == ['scene:b']
    assert all('harbor ' + k not in str(models.requests) for k in ['old', 'hidden', 'masked', 'omitted', 'deleted'])
    result = Recall(settings).run('harbor', mode='lookup', exclude_ids=['omitted'], **SEMANTIC)
    assert set(result['selected_refs']) == {'event:a', 'scene:b', 'event:hidden', 'scene:old'}
    assert {d['ref'] for d in models.calls[0]} == {'event:a', 'scene:b'}


def test_project_policy_precedes_ranking_and_cooldown(models):
    project = {'metadata': {'domain': 'project'}}
    settings = models.make([('a', 'event', .8, {}), ('alpha', 'scene', .99, project),
                            ('alpha2', 'scene', .9, project)], domains={'project': 'explicit_only'})
    models.first = 'M1'
    assert auto(settings)['selected_refs'] == ['event:a']
    assert 'Project' not in models.requests[-1]['state']
    models.second = 'M2'
    assert auto(settings, 'harbor alpha2')['selected_refs'] == ['event:a', 'scene:alpha2']
    assert models.requests[-1]['state'].count('[Project]') == 1
    models.fail = True
    assert not auto(settings, 'harbor alpha2', delivered_ids=['event:a'])['selected_refs']
    models.fallback = lambda docs: {'event:a': .1, 'scene:alpha2': .98}
    assert auto(settings, 'harbor alpha2')['selected_refs'] == ['scene:alpha2']


def test_two_project_choices_cannot_fill_both_slots(models):
    settings = models.make([(k, 'scene', score, {'metadata': {'domain': 'project'}})
                            for k, score in [('p1', .99), ('p2', .9)]])
    models.first, models.second = 'M1', 'M2'
    assert auto(settings)['selected_refs'] == ['scene:p1']


def volumes(store):
    for arc, names in [('north', ['n1', 'n2']), ('south', ['s1', 's2'])]:
        store.create(arc, 'narrative', arc + ' coast', 'full narrative stays private', metadata={'arc_key': arc})
        for name in names:
            annotate(store, store.read(name), 'harbor')
            store.conn.execute("INSERT INTO narrative_materials VALUES (?,1,'fixture','scene',?,'linked','{}')",
                               (arc, name))


@pytest.mark.parametrize('strict', [False, True])
def test_multivolume_is_default_without_choice_or_outside_probes(models, strict):
    from serein.configured_models import effective_settings
    rows = [(k, 'scene', .99-i*.01, {}) for i, k in enumerate(['n1', 'n2', 's1', 's2', 'x1'])]
    settings = models.make(rows, prepare=volumes, tagged_entities_only=strict, choice_reranker=None)
    with host(settings) as client:
        assert 'multi_arc_enabled' not in client.get('/v1/settings').json()['recall']
        effective = effective_settings(settings)
        result = auto(effective)
        assert result['candidate_retrieval']['entity_scope']['arc_keys'] == ['north','south']
        assert {d['ref'] for d in models.calls[-1]} == {'scene:n1','scene:n2','scene:s1','scene:s2'}
        auto(effective, 'harbor north coast')
        assert {d['ref'] for d in models.calls[-1]} == {'scene:n1','scene:n2'}
        assert not models.requests


def test_multivolume_and_outside_probes_do_not_bypass_scope(models):
    rows = [(k, 'scene', .99-i*.01, {}) for i, k in enumerate(['n1', 'n2', 's1', 's2', 'x1', 'x2', 'x3'])]
    settings = models.make(rows, prepare=volumes, tagged_entities_only=True)
    models.first, models.second = 'M5', 'M1'
    models.use = {'M5': .94}
    result = auto(settings)
    assert result['candidate_retrieval']['entity_scope']['arc_keys'] == ['north', 'south']
    assert result['candidate_retrieval']['outside_probe_count'] == 2
    assert result['selected_refs'] == []  # a failed primary cannot promote a complement
    assert 'harbor x3' not in models.requests[0]['state']
    models.use = {'M5': .96}
    assert auto(settings)['selected_refs'] == ['scene:x1', 'scene:n1']
    models.fail = True
    auto(settings)
    assert {d['ref'] for d in models.calls[-1]} == {'scene:n1', 'scene:n2', 'scene:s1', 'scene:s2'}
    models.fail = False
    models.first, models.second = 'M1', 'NONE'
    result = auto(settings, 'harbor north coast')
    assert result['candidate_retrieval']['candidate_count'] == 2
    assert 'harbor s1' not in models.requests[-1]['state'] and 'harbor x1' not in models.requests[-1]['state']
    assert 'full narrative stays private' not in str(models.requests)


def test_current_tags_only_and_immediate_binding_invalidation(models):
    def prepare(store):
        source = store.add_source('raw/c', 'Baypoint by the harbor and an unrelated 《OldTitle》')
        store.bind('tag', source)
        annotate(store, store.read('tag'), 'Baypoint')
        store.bind('legacy', store.add_source('raw/d', 'We visited 《OldTitle》'))

    rows = [(f'base{i}', 'scene', .99-i*.02, {}) for i in range(6)]
    settings = models.make(rows + [('tag', 'scene', .3, {}), ('legacy', 'event', .2, {})],
                           prepare=prepare, tagged_entities_only=True)
    rebuild_entities(settings)
    def lookup(text):
        return Recall(settings).run(text, mode='lookup', method='lexical')['selected_refs']

    assert not lookup('OldTitle')
    assert lookup('Baypoint') == ['scene:tag']
    assert auto(settings, '还记得 Baypoint 吗')['candidate_retrieval']['entity_expansion_count'] == 1
    assert 'harbor tag' in models.requests[-1]['state']
    assert 'OldTitle' not in models.requests[-1]['state']
    with Store(settings.database) as store:
        store.bind('tag', store.add_source('raw/new', 'Changed binding'))
    assert not lookup('Baypoint')
    assert auto(settings, '还记得 Baypoint 吗')['candidate_retrieval']['entity_expansion_count'] == 0


def test_configuration_is_explicit_and_does_not_accept_inline_keys(tmp_path):
    path = tmp_path/'config.toml'
    path.write_text('[storage]\ndatabase="example.db"\n[recall]\nrerank_lookup=true\n'
                    '[recall.choice_reranker]\nendpoint="https://choices.invalid/rank"\n'
                    'api_key_env="FIXTURE"\nmodel="example"\n', encoding='utf-8')
    assert load_settings(path).recall['rerank_lookup']
    path.write_text(path.read_text('utf-8') + 'api_key="inline"\n', encoding='utf-8')
    with pytest.raises(ValueError):
        load_settings(path)


def test_passage_coverage_rejects_windows_crossing_hidden_sections():
    from serein.recall.passages import full_coverage, regions
    doc = {'kind': 'scene', 'body_md': ('## Note\none line\n## Comment\nnot evidence\n' * 120)}
    spans = regions(doc)
    assert full_coverage(doc, reversed(spans))
    assert not full_coverage(doc, [(0, len(doc['body_md']))])


def test_http_lookup_and_authentication_use_the_configured_mode(models):
    with host(models.make()) as client:
        request = {'query': 'harbor', 'mode': 'lookup', 'method': 'semantic', 'limit': 1}
        denied = client.post('/v1/recall', json=request, headers={'Authorization': 'Bearer incorrect'})
        assert denied.status_code in (401, 403)
        assert not models.embedded and not models.calls and not models.requests
        result = client.post('/v1/recall', json=request).json()
        assert result['selected_refs'] == ['scene:b'] and result['injected'] is False
        models.fallback = lambda docs: {}
        text = mcp(client, mode='lookup')
        assert text.startswith('[typed_memory ref=event:a]') and 'original retrieval order' in text
        assert not models.requests


def test_recheck_visibility_and_revision_after_scoring(models):
    settings = models.make()
    def change_while_scoring(docs):
        with Store(settings.database) as store:
            store.set_lifecycle('b', 'deleted')
            store.revise('a', expected_revision=1, title='revised', body_md='unscored content')
        return {'event:a': .96, 'scene:b': .99}
    models.fallback = change_while_scoring
    models.fail = True
    result = auto(settings)
    assert not result['selected_refs'] and not result['context']
    assert result['suppressed'].get('state_changed_before_read') == 1
    assert result['suppressed'].get('revision_changed_before_read') == 1


def test_bad_scores_from_both_providers_never_inject_vectors(models):
    models.fail = True
    def broken(docs):
        raise RerankerProviderError('timeout', 'sensitive provider diagnostic')
    models.fallback = broken
    result = auto(models.make())
    assert not result['selected_refs'] and not result['context']
    assert result['reranker_error'] == 'timeout' and 'sensitive provider' not in str(result)


def test_deadline_after_choice_prevents_a_second_call(models, monkeypatch):
    import time
    settings = models.make()
    clock = [time.monotonic()]
    def delayed(*args, **kwargs):
        clock[0] += 4
        raise httpx.ReadTimeout('unavailable')
    monkeypatch.setattr(httpx, 'post', delayed)
    monkeypatch.setattr('serein.recall.typed_surface.time', SimpleNamespace(monotonic=lambda: clock[0]))
    result = auto(settings, deadline_at=clock[0] + 3)
    assert result['reason'] == 'hook_deadline_before_reranker'
    assert not result['selected_refs'] and not models.calls


def test_confident_personal_context_can_replace_a_project_without_adding_a_second_card(models, monkeypatch):
    settings = models.make([('p', 'event', .99, {'metadata': {'domain': 'project'}}), ('b', 'scene', .9, {})])
    def personal(url, *, json, **kwargs):
        assert 'ordinary' in json['questions']
        return httpx.Response(200, request=httpx.Request('POST', url), json={'answers': {
            'purpose': {'probabilities': {'TASK': .01}}, 'focus': {'probabilities': {'LIFE': .98}},
            'best': {'choice': 'M1'}, 'ordinary': {'choice': 'M2'}, 'pairM1': {'choice': 'NONE'},
            'rateM1': {'probabilities': {'USE': .98}}, 'rateM2': {'probabilities': {'USE': .97}}}})
    monkeypatch.setattr(httpx, 'post', personal)
    assert auto(settings)['selected_refs'] == ['scene:b']

def test_manual_mcp_skips_chat_classifier_but_keeps_visibility(models):
    settings = models.make([('a','event',.96,{}), ('b','scene',.89,{}),
                            ('old','scene',.99,{'lifecycle':'archived'}),
                            ('off','scene',.97,{'manual_surface':False}),
                            ('private','event',.96,{'metadata':{'domain':'masked'}})],
                           domain_rules={'event':{'masked':'excluded'}})
    models.route = 'skip'
    question = '帮我查一下上次讨论的相册导出按钮的位置。'
    with host(settings) as client:
        for arguments in ({}, {'fallback':False}, {'method':'semantic'}):
            result = mcp(client, query=question, exclude_ids=['event:a'], **arguments)
            assert '[typed_memory ref=scene:b]' in result and 'Manual fallback' not in result
            assert all(ref not in result for ref in ('scene:off','scene:old','event:private','event:a'))
        assert 'scene:b' not in mcp(client, query=question, mode='surface')
        assert 'scene:off' in mcp(client, query=question, mode='lookup')
        assert auto(settings, query=question)['status'] == 'skipped'
        assert not models.requests


def test_choice_web_setting_controls_actual_provider_without_echoing_key(models, monkeypatch):
    from serein.configured_models import effective_settings
    from serein.adapters.choice_reranker import JEV
    monkeypatch.setenv('SEREIN_CHOICE_KEY', 'private-synthetic-key')
    settings = models.make(choice_reranker=None)
    with host(settings) as client:
        initial = client.get('/v1/settings').json()
        assert initial['recall']['choice_enabled'] is False
        assert initial['choice_provider'] == {'key_configured':True, 'custom':False}
        assert 'private-synthetic-key' not in str(initial)
        for invalid in ('true', 1, None):
            assert client.patch('/v1/settings',json={'recall':{'choice_enabled':invalid}}).status_code == 422
        for enabled in (True, False):
            response = client.patch('/v1/settings',json={'recall':{'choice_enabled':enabled}})
            assert response.status_code == 200 and response.json()['recall']['choice_enabled'] == enabled
            assert 'private-synthetic-key' not in response.text
            models.requests.clear()
            def post(url, **kwargs):
                assert url == JEV['endpoint']
                assert kwargs['headers']['Authorization'] == 'Bearer private-synthetic-key'
                models.requests.append(kwargs['json'])
                raise httpx.ReadTimeout('synthetic timeout')
            monkeypatch.setattr(httpx,'post',post)
            result = auto(effective_settings(settings))
            assert result['selected_refs']
            assert len(models.requests) == int(enabled)
        assert client.get('/v1/settings').json()['recall']['choice_enabled'] is False


def test_custom_provider_can_be_disabled_without_erasing_toml(models):
    from serein.configured_models import effective_settings
    settings = models.make()
    with host(settings) as client:
        assert client.get('/v1/settings').json()['recall']['choice_enabled']
        for enabled in (False, True):
            assert client.patch('/v1/settings',json={'recall':{'choice_enabled':enabled}}).is_success
            models.requests.clear()
            effective = effective_settings(settings)
            assert effective.recall['choice_reranker'] == CHOICE
            auto(effective)
            assert len(models.requests) == int(enabled)
