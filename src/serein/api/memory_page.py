"""Dashboard-only pagination. Select keys before projecting bodies or evidence."""
import json
import re
from typing import Literal

from pydantic import BaseModel, Field

from ..compat.events import Events
from ..compat.scenes import SCENE_DAY_SQL, SCENE_TIME_SQL
from ..compat.germany.fact_events import _normalized_search_text
from ..core.personal import Personal

SIZE = 50


class MemoryPage(BaseModel):
    kind: Literal['scene', 'event', 'fact', 'preference']
    view: str = 'all'
    query: str = ''
    page: int = Field(default=1, ge=1, le=2147483647)
    locate: str = ''
    selection: bool = False


def _scene_text(title, body):
    paragraphs = [p.strip() for p in re.split(r'\n\s*\n', body.replace('\r', '\n')) if p.strip()]
    excerpt = re.sub(r'^\s{0,3}#{1,6}\s+', '', paragraphs[0]) if paragraphs else ''
    excerpt = ' '.join(re.sub(r'[*_`>#-]+', '', excerpt).split())
    return ' '.join([title, excerpt[:107] + '…' if len(excerpt) > 108 else excerpt, *paragraphs])


def _preference_text(payload):
    value = json.loads(payload)
    return '\n'.join([value['content'], value['reason'], *value['keywords']])


def select_page(store, request):
    conn = store.conn
    conn.create_function('fold', 1, _normalized_search_text, deterministic=True)
    kind = request.kind
    params = {'kind': kind, 'needle': _normalized_search_text(request.query.strip())}
    favorite = "coalesce(f.deleted=0 AND json_extract(f.payload_json,'$.favorite')=1,0)"
    if kind == 'scene':
        conn.create_function('scene_text', 2, _scene_text)
        base = f"""SELECT d.id, d.updated_at, d.lifecycle AS state, {favorite} AS favorite,
            {SCENE_DAY_SQL} AS stamp, {SCENE_TIME_SQL} AS recorded,
            r.title, r.body_md
            FROM documents d JOIN revisions r ON r.document_id=d.id AND r.number=d.revision
            LEFT JOIN personal_records f ON f.scope='favorite' AND f.key=d.id
            WHERE d.kind='scene' AND d.lifecycle!='deleted'"""
        views = {'all': '1', 'sunken': "state='archived'", 'emergent': "state!='archived'", 'favorite': 'favorite'}
        search = """instr(fold(scene_text(title,body_md)),:needle) OR EXISTS (
            SELECT 1 FROM personal_records a WHERE a.scope='annotation' AND a.deleted=0 AND a.document_id=b.id
            AND instr(fold(json_extract(a.payload_json,'$.author')||' '||json_extract(a.payload_json,'$.content')),:needle))"""
    elif kind == 'preference':
        conn.create_function('preference_text', 1, _preference_text)
        base = """SELECT key AS id, updated_at AS stamp, NULL AS recorded, payload_json,
            json_extract(payload_json,'$.subject') AS subject FROM personal_records
            WHERE scope='preference' AND deleted=0"""
        views = {'all': '1', 'user': "subject='user'", 'ai': "subject='ai'", 'shared': "subject='shared'"}
        search = 'instr(fold(preference_text(payload_json)),:needle)'
    else:
        base = f"""SELECT e.item_id AS id, e.status AS state, {favorite} AS favorite,
            coalesce(nullif(e.local_end_date,''),e.local_date)||'T'||
            coalesce(nullif(e.local_end_time,''),e.local_start_time) AS stamp,
            julianday(e.source_ended_at) AS recorded, e.title, e.body
            FROM fact_events e LEFT JOIN personal_records f ON f.scope='favorite' AND f.key=e.item_id
            WHERE e.item_type=:kind AND e.status IN ('active','archived')"""
        views = {'all': "state='active'", 'archived': "state='archived'", 'favorite': 'favorite'}
        search = 'instr(fold(title),:needle) OR instr(fold(body),:needle)'

    # Only fixed SQL fragments enter the query. Sidebar counts ignore the search box.
    if request.view not in views:
        raise ValueError('Invalid memory filter')
    where = f'FROM ({base}) b WHERE {views[request.view]}'
    if params['needle']:
        where += f' AND ({search})'
    order = 'ORDER BY stamp DESC, recorded DESC, id DESC'
    if request.selection:
        # Explicit select-all needs only stable identities and Scene write preconditions.
        cols = 'id,updated_at' if kind == 'scene' else 'id'
        return {'selection': [dict(row) for row in conn.execute(f'SELECT {cols} {where} {order}', params)]}
    counts = ','.join(f'count(*) FILTER (WHERE {expr}) AS "{name}"' for name, expr in views.items())
    totals = dict(conn.execute(f'SELECT {counts} FROM ({base})', params).fetchone())
    total = conn.execute(f'SELECT count(*) {where}', params).fetchone()[0] if params['needle'] else totals[request.view]
    page = min(request.page, max(1, (total + SIZE - 1) // SIZE))
    if request.locate:
        rank = conn.execute(f'SELECT pos FROM (SELECT id,row_number() OVER ({order}) AS pos {where}) WHERE id=:target',
                            {**params, 'target': request.locate}).fetchone()
        if rank:
            page = (rank[0] - 1) // SIZE + 1
    ids = [row[0] for row in conn.execute(f'SELECT id {where} {order} LIMIT :size OFFSET :start',
                                         {**params, 'size': SIZE, 'start': (page-1)*SIZE})]
    result = {'page': page, 'count': total, 'counts': totals, 'limit': SIZE}
    if kind == 'scene':
        return {**result, 'ids': ids}
    if not ids:
        return {**result, 'items': []}

    slots = ','.join('?' for _ in ids)
    if kind == 'preference':
        records = conn.execute(f"""SELECT * FROM personal_records
            WHERE scope='preference' AND key IN ({slots})""", ids)
        items = {row['key']: Personal.record(row) for row in records}
    else:
        records = conn.execute(f"""SELECT e.*, {favorite} AS favorite,
            coalesce(f.revision,0) AS favorite_revision,
            (SELECT count(*) FROM fact_event_sources s WHERE s.item_id=e.item_id) AS source_count
            FROM fact_events e LEFT JOIN personal_records f ON f.scope='favorite' AND f.key=e.item_id
            WHERE e.item_id IN ({slots})""", ids)
        items = {}
        for row in records:
            key = row['item_id']
            item = Events._row_payload(conn, row, include_sources=False)
            if kind == 'event':
                item['surface_state'] = store.surface_state(key)
            items[key] = item
    return {**result, 'items': [items[key] for key in ids]}
