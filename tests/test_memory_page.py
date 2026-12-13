"""Synthetic, authenticated dashboard page contracts."""
from test_live_clients import live
from test_live_events import item
from test_live_relations import seed
from serein.compat.events import Events
from serein.compat.scenes import Scenes
from serein.core.reader import Reader
from serein.core.personal import Personal
from serein.core.store import Store


def page(client, kind, **kwargs):
    response = client.post('/api/serein/memory-page', json={'kind': kind, **kwargs})
    assert response.status_code == 200, response.text
    return response.json()


def test_memory_event_pages_search_favorites_and_sources(live):
    settings, client = live
    events = Events(settings.database)
    rows = [item(f'独特内容-{i:03}', f'synthetic:{i}') for i in range(103)]
    for i, row in enumerate(rows):
        row['source_refs'][0]['message_id'] = str(i)
    assert events.write_many(rows)['inserted'] == 103
    pages = [page(client, 'event', page=i) for i in (1, 2, 3)]
    assert [len(p['items']) for p in pages] == [50, 50, 3]
    keys = [r['item_id'] for p in pages for r in p['items']]
    assert keys == sorted(set(keys), reverse=True)
    last = pages[-1]['items'][-1]
    assert 'source_refs' not in last and last['source_count'] == 1
    assert page(client, 'event', query=last['body'])['items'] == [last]
    assert page(client, 'event', query='absent', page=7)['page'] == 1
    assert page(client, 'event', page=7)['page'] == 3
    assert page(client, 'event', selection=True)['selection'] == [{'id': key} for key in keys]
    key = keys[-1]
    Personal(settings.database).save('favorite', key, {'favorite': True}, document_id=key)
    events.set_status(key, 'archived')
    assert page(client, 'event', view='archived')['items'][0]['item_id'] == key
    saved = page(client, 'event', view='favorite', query=last['body'])
    assert saved['counts'] == {'all': 102, 'archived': 1, 'favorite': 1}
    assert saved['items'][0]['favorite_revision'] == 1
    assert client.post('/api/fact-events/read-many', json={'item_ids':[key]}).json()['items'][0]['source_refs']
    assert len(client.get('/api/fact-events?type=event&limit=500').json()['items']) == 102
    fact = {**item('一条事实', 'synthetic:fact'), 'type':'fact', 'title':'', 'recallable':None}
    assert events.write_many([fact])['inserted'] == 1
    assert page(client, 'fact', query='事实')['count'] == 1


def test_scene_pages_locate_annotations_and_preferences(live):
    settings, client = live
    assert page(client, 'scene')['scenes'] == []
    personal = Personal(settings.database)
    with Store(settings.database) as store, store.transaction(immediate=True):
        for i in range(103):
            store.create(
                f'scene_{i:03}', 'scene', '页', f'正文 {i:03}', metadata={'date': '2026-01-01'},
                lifecycle='archived' if i == 0 else 'active')
            Personal.save_in_store(store, 'preference', f'p{i:03}', {
                'subject': 'ai' if i == 0 else 'user', 'polarity': 'like',
                'content':'阅读', 'reason':'听雨', 'keywords':[f'文章{i:03}']})
    key = 'scene_000'
    personal.save('favorite', key, {'favorite':True}, document_id=key)
    personal.save('annotation', 'note', {'role':'user', 'author':'User', 'content':'Unique'}, document_id=key)
    result = page(client, 'scene', locate=key)
    assert result['page'] == 3 and len(result['scenes']) == 3
    assert result['counts'] == {'all':103, 'sunken':1, 'emergent':102, 'favorite':1}
    assert page(client, 'scene', query='user unique', view='favorite')['scenes'][0]['source_id'] == key
    assert page(client, 'scene', view='sunken', selection=True)['selection'][0]['id'] == key
    assert len(client.post('/api/serein/memory-projection', json={}).json()['scenes']) == 103
    assert len(page(client, 'preference', page=3)['items']) == 3
    assert page(client, 'preference', query='文章000', view='ai')['items'][0]['key'] == 'p000'


def test_filtered_scene_keeps_related_navigation(live):
    _, client = live
    source, target, proposal = seed(client)
    client.post('/api/scene-edge-proposals/review', json={
        'proposal_id':proposal, 'decision':'accept', 'confirm':'ACCEPT_SCENE_EDGE'}).raise_for_status()
    result = page(client, 'scene', query='听了一整晚')
    assert [r['source_id'] for r in result['scenes']] == [source]
    assert result['relatedTitles'][target] and len(result['edges']) == 1


def test_same_day_scenes_use_recorded_time_before_paging(live):
    settings, client = live
    with Store(settings.database) as store, store.transaction():
        for n in range(51):
            store.create(f'scene_{50-n:03}', 'scene', 'Time', 'Synthetic',
                         metadata={'date': '2026-01-02', 'created': f'2026-01-02T04:{n:02}:00Z'})
        store.create('scene_z', 'scene', 'Time', 'Earlier in UTC',
                     metadata={'date': '2026-01-02', 'created': '2026-01-02T11:59:00+08:00'},
                     updated_at='2026-02-01T00:00:00Z')
        store.create('scene_backdated', 'scene', 'Time', 'Backdated',
                     metadata={'date': '2026-01-01', 'created': '2026-01-03T10:00:00Z'})
    expected = [f'scene_{n:03}' for n in range(51)] + ['scene_z', 'scene_backdated']

    def ids(result):
        return [row['source_id'] for row in result['scenes']]

    url = '/api/serein/memory-projection'
    assert ids(client.post(url, json={}).json()) == expected
    assert ids(page(client, 'scene', query='Time')) == expected[:50]
    assert ids(page(client, 'scene', locate='scene_050')) == expected[50:]
    assert [r['id'] for r in page(client, 'scene', selection=True)['selection']] == expected
    assert [r['id'] for r in client.get('/api/handoff-scenes').json()['items']] == expected


def test_originals_order_by_instant_then_numeric_message_across_reads(live):
    settings, client = live
    event = item()
    ref = event['source_refs'][0]
    refs = [{**ref, 'message_id': mid, 'content': mid, 'created_at': stamp,
             'evidence_kind': 'primary' if mid == '9' else 'supporting'}
            for mid, stamp in [('11', '2026-01-02 03:05:00'), ('10', '2026-01-02T03:04:00Z'),
                               ('9', '2026-01-02T11:04:00+08:00'), ('8', '2026-01-02T03:03:59Z')]]
    with Store(settings.database) as store:
        store.create('scene_time', 'scene', 'Time', 'Synthetic')
    scenes = Scenes(settings.database)
    bound = scenes.bind('scene_time', refs)
    expected = ['8', '9', '10', '11']
    assert [r['message_id'] for r in bound['evidence_refs']] == expected
    event_id = Events(settings.database).write_many([{**event, 'source_refs': refs}])['items'][0]['item_id']
    with Reader(settings.database) as reader:
        for doc in ('scene_time', event_id):
            assert [r['content'] for r in reader.read(doc)['evidence']] == expected
    result = client.post('/api/fact-events/read-many', json={'item_ids': [event_id], 'include_sources': True}).json()
    assert [r['message_id'] for r in result['items'][0]['source_refs']] == expected
    removed = scenes.unbind('scene_time', [bound['evidence_refs'][1]['id']])
    assert [r['message_id'] for r in removed['evidence_refs']] == ['8', '10', '11']


def test_event_order_within_one_minute(live):
    settings, client = live
    rows = []
    for n in range(10):
        event = item(f'Time {n}', f'test:{n}')
        event['source_refs'][0].update(message_id=str(n + 10), created_at=f'2026-01-02T04:30:0{n}Z')
        rows.append(event)
    Events(settings.database).write_many(rows)
    expected = [event['body'] for event in reversed(rows)]
    items = client.get('/api/fact-events?type=event&memory_page=1').json()['items']
    assert [event['body'] for event in items] == expected
    assert [event['body'] for event in page(client, 'event')['items']] == expected


def test_equal_time_opaque_ids_follow_archive_not_selection_or_lexical_order(live):
    from serein.compat.raw_archive import raw_archive

    settings, _ = live
    stamp = '2026-01-02T03:04:00Z'
    expected = ['z-question', 'a-reply']
    raw_archive(settings).ingest([
        {'source_event_id': mid, 'role': role, 'created_at': stamp, 'session_id': 'one', 'text': mid}
        for mid, role in zip(expected, ['user', 'assistant'])], source='synthetic')
    refs = [{'source_system': 'synthetic', 'session_id': 'one', 'message_id': mid,
             'role': role, 'created_at': stamp, 'content': mid, 'binding_method': 'archive_pipeline',
             'evidence_kind': 'primary' if role == 'user' else 'supporting'}
            for mid, role in zip(reversed(expected), ['assistant', 'user'])]
    with Store(settings.database) as store:
        store.create('scene_tie', 'scene', 'Time', 'Synthetic')
    scenes = Scenes(settings.database)
    scenes.bind('scene_tie', refs)
    events = Events(settings.database)
    event_id = events.write_many([{**item(), 'source_refs': refs}])['items'][0]['item_id']
    assert [r['message_id'] for r in scenes.evidence('scene_tie')['evidence_refs']] == expected
    assert [r['message_id'] for r in events.read(event_id, include_sources=True)['source_refs']] == expected
    with Reader(settings.database) as reader:
        assert [r['content'] for r in reader.read(event_id)['evidence']] == expected
