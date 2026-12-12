"""Synthetic, authenticated dashboard page contracts."""
from test_live_clients import live
from test_live_events import item
from test_live_relations import seed
from serein.compat.events import Events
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
