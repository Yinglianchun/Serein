"""Verify a single stale reservation without replaying or modifying a frozen plan."""
from collections import Counter, defaultdict
import json

from ..core.store import Conflict, Store, digest, encode, now
from ..work_tasks import _get
from . import pipeline as p
from .pipeline_recovery import _message_key, _same_scope


def _require(condition):
    if not condition:
        raise Conflict('无法完整核对这批原话的处理记录，待办已保留。')


def _messages(rows):
    by_id = {m['id']: m for m in rows}
    _require(len(by_id) == len(rows) and all(type(i) is int for i in by_id))
    return by_id


def _event_owners(conn, operation, count, messages, settled):
    """An inherited or unrelated source in another Event is not a receipt."""
    row = conn.execute('SELECT result_json FROM fact_event_settlement_operations WHERE operation_id=?',
                       (operation,)).fetchone()
    _require(row)
    receipt = json.loads(row[0])
    items = receipt['items']
    _require(receipt['ok'] is True and receipt['operation_id'] == operation and
             len(items) == count == len({item['item_id'] for item in items}))
    expected = {(m['source'], m['original_session_id'], m['source_event_id'] or str(i)): m
                for i, m in messages.items()}
    _require(len(expected) == len(messages))
    owners = defaultdict(set)
    for index, item in enumerate(items):
        origin = f'assistant_bridge:{operation}:{index}'
        _require(item['origin_id'] == origin and item['status'] == 'inserted')
        refs = {p.source_key(ref): ref for ref in item['source_refs']}
        _require(len(refs) == len(item['source_refs']))
        sources = {p.source_key(s): s for s in conn.execute(
            'SELECT * FROM fact_event_sources WHERE item_id=?', (item['item_id'],))}
        keys = refs.keys() & expected.keys()
        _require(keys == sources.keys() & expected.keys())
        if not keys:
            continue
        detail = conn.execute("""SELECT d.details_json FROM fact_events e
            JOIN pipeline_event_details d ON d.event_id=e.item_id
            WHERE e.item_id=? AND e.origin_id=? AND e.fingerprint=?""",
            (item['item_id'], origin, item['fingerprint'])).fetchone()
        _require(detail)
        roles = json.loads(detail[0])['source_activity_roles']
        for key in keys:
            m, bound, ref = expected[key], sources[key], refs[key]
            _require(m['id'] in settled and roles.get(str(m['id'])) in p.latest.EVENT_ACTIVITY_ROLES)
            for field, value in (('role', m['role']), ('created_at', m['created_at']), ('content', m['content']),
                                 ('content_sha256', digest(m['content'])), ('binding_method', 'archive_pipeline')):
                _require(bound[field] == ref[field] == value)
            owners[m['id']].add(item['item_id'])
    _require(owners.keys() == settled)
    return {event for ids in owners.values() for event in ids}


def _verify_operation(conn, pending, operation, outcomes, messages):
    row = conn.execute("SELECT * FROM pipeline_batches WHERE id=? AND scope=? AND status='done'",
                       (operation, pending['scope'])).fetchone()
    _require(row)
    data, result = json.loads(row['input_json']), json.loads(row['result_json'])
    _require(data['scope'] == pending['scope'] and result['status'] == 'processed' and
             result['batch_id'] == operation and result['processed_originals'] >= len(outcomes))
    if result['events'] == 0:
        _require(not conn.execute('SELECT 1 FROM fact_event_settlement_operations WHERE operation_id=?',
                                  (operation,)).fetchone())
    routing = _messages(data['routing_messages'])
    if result.get('manual_skip') is True:
        old = conn.execute("SELECT * FROM pipeline_batches WHERE id=? AND scope=? AND status='superseded_repair'",
                           (data['rebuild_of'], pending['scope'])).fetchone()
        _require(old)
        # The replacement can be compacted. The confirmed plan keeps the exact
        # stable subset even when its Router frame also includes a parked tail.
        audit = json.loads(old['result_json'])
        stable = _messages(json.loads(old['input_json'])['messages'])
        _require(audit['recovery_action'] == 'skip' and audit['replacement_batch_id'] == operation
                 and audit['confirmed_at'] and result['events'] == 0
                 and result['processed_originals'] == result['skipped'] == len(audit['source_message_ids']) == len(stable)
                 and set(audit['source_message_ids']) == stable.keys())
        _require(all(v == 'manual_skip' and _message_key(routing[i]) == _message_key(messages[i]) == _message_key(stable[i])
                     for i, v in outcomes.items()))
        return set()

    outputs = [json.loads(j[0]) for j in conn.execute(
        "SELECT output_json FROM pipeline_jobs WHERE batch_id=? AND role LIKE 'event_curator:%' AND output_json IS NOT NULL",
        (operation,))]
    adopted = any(type(i) is int and i == pending['id'] for out in outputs for i in out.get('adopt_pending_material_ids', []))
    if adopted:
        _require(set(outcomes) == set(messages) and set(outcomes.values()) == {'settled'})
    else:
        _require(all(_message_key(routing[i]) == _message_key(messages[i]) for i in outcomes))
    skipped = {i for i, v in outcomes.items() if v == 'skipped'}
    settled = {i for i, v in outcomes.items() if v == 'settled'}
    _require(len(skipped) + len(settled) == len(outcomes) and len(skipped) <= result['skipped']
             and len(settled) <= result['processed_originals'] - result['skipped'])
    if skipped:
        # A count alone cannot establish which originals the Curator skipped.
        _require(skipped <= {i for out in outputs for i in out.get('skip_unit_roots', []) if type(i) is int})
    if result['events'] == 0:
        _require(not settled)
        return set()
    return _event_owners(conn, operation, result['events'], {i: messages[i] for i in outcomes}, settled)


def _proof(conn, pending_id, viewed=None):
    row = conn.execute("""SELECT pm.*,b.input_json,b.result_json,b.status AS batch_status
        FROM pipeline_pending_materials pm JOIN pipeline_batches b ON b.id=pm.batch_id AND b.scope=pm.scope
        WHERE pm.id=? AND pm.status='open' AND b.status IN ('done','waiting_materials','superseded_repair')""",
        (pending_id,)).fetchone()
    _require(row and json.loads(row['resolved_event_ids_json']) == [])
    ids = json.loads(row['source_ids_json'])
    _require(isinstance(ids, list) and ids and all(type(i) is int and i > 0 for i in ids) and len(set(ids)) == len(ids))
    data = json.loads(row['input_json'])
    _require(data['scope'] == row['scope'] and not data.get('isolation_parent') and not data.get('isolated_groups'))
    previous = json.loads(row['result_json'])
    if row['batch_status'] != 'superseded_repair':
        expected = 'processed' if row['batch_status'] == 'done' else 'retained'
        _require(previous['status'] == expected and previous['batch_id'] == row['batch_id']
                 and not previous.get('isolation_receipt'))
    frozen = _messages(data['routing_messages'])
    if 'messages' in data:
        stable = _messages(data['messages'])
    else:
        # Compaction only keeps the Router frame. A subset could be parked context.
        _require(row['batch_status'] == 'done' and data.get('task_snapshot_compacted') is True
                 and set(ids) == set(frozen))
        stable = frozen
    messages = {i: frozen[i] for i in ids}
    _require(_same_scope(data, messages.values()) and
             all(_message_key(stable[i]) == _message_key(m) for i, m in messages.items()))
    if viewed is not None:
        _require(viewed['batch_id'] == row['batch_id'] and _messages(viewed['messages']) == messages)
    # A partially completed batch also keeps its already committed siblings in messages.
    originals = conn.execute("""SELECT r.*, rp.operation_id, rp.outcome FROM raw_events r
        JOIN raw_processing rp ON rp.raw_id=r.id WHERE r.id IN (SELECT value FROM json_each(?))""",
        (encode(list(stable)),)).fetchall()
    _require(len(originals) == len(stable) == len({r['id'] for r in originals}))
    # No other live reservation may own even part of this material.
    for other, in conn.execute("""SELECT source_ids_json FROM pipeline_pending_materials
            WHERE id<>? AND status IN ('open','running')""", (pending_id,)):
        _require(messages.keys().isdisjoint(json.loads(other)))
    # A Curator can already have requested this reservation while it still
    # appears open. Do not invalidate that frozen read or adoption.
    for output, in conn.execute(f"""SELECT j.output_json FROM pipeline_batches b
            JOIN pipeline_jobs j ON j.batch_id=b.id
            WHERE b.scope=? AND b.id<>? AND b.status IN ({p.UNFINISHED},'waiting_materials')
              AND j.role LIKE 'event_curator:%' AND j.output_json IS NOT NULL""",
            (row['scope'], row['batch_id'])):
        job = json.loads(output)
        _require((job.get('context_request') or {}).get('pending_material_id') != pending_id
                 and pending_id not in job.get('adopt_pending_material_ids', []))
    operations = defaultdict(dict)
    counts = Counter()
    for raw in originals:
        i = raw['id']
        if i not in messages:
            _require(raw['operation_id'] == row['batch_id'] and raw['outcome'] in ('settled', 'skipped'))
            continue
        current = p.task_message(raw)
        _require(_message_key(current) == _message_key(messages[i]) and current['metadata'] == messages[i]['metadata'])
        operations[raw['operation_id']][i] = raw['outcome']
        counts[raw['outcome']] += 1
    if row['batch_status'] == 'superseded_repair':
        _require(set(counts) == {'manual_skip'} and set(operations) == {previous['replacement_batch_id']})
    events = set()
    for operation, outcomes in operations.items():
        events.update(_verify_operation(conn, row, operation, outcomes, messages))
    result = {key: counts[key] for key in ('settled','skipped','manual_skip')}
    result['event_ids'] = sorted(events)
    result['revision'] = digest(encode([dict(row), operations, result]))
    return result


def _verified(conn, pending_id, viewed=None):
    required = {'raw_processing', 'raw_events', 'pipeline_pending_materials', 'pipeline_batches', 'pipeline_jobs',
                'fact_events', 'fact_event_sources', 'pipeline_event_details', 'fact_event_settlement_operations'}
    if not required.issubset(name for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")):
        return None
    try:
        return _proof(conn, pending_id, viewed)
    except (Conflict, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        # An incomplete historical receipt must not disable reading the originals.
        return None


def preview(database, detail):
    if detail['status'] == 'open':
        with Store(database, read_only=True) as store, store.transaction():
            return _verified(store.conn, detail['id'], detail)


def resolve(database, pending_id, revision, confirm):
    if type(pending_id) is not int or confirm != 'RESOLVE_PROCESSED_PENDING':
        raise ValueError('请先核对并确认结清这份待办')
    # Share the worker's BEGIN IMMEDIATE exclusion without starting a run or
    # replacing its status. Never recover a lease from inside this transaction.
    with Store(database) as store, store.transaction(immediate=True):
        if _get(store, 'pipeline')['status'] in ('queued','running','awaiting_agent'):
            raise Conflict('整理正在进行，请结束后重新查看待办。')
        proof = _verified(store.conn, pending_id)
        if not proof or revision != proof['revision']:
            raise Conflict('待办或处理记录已变化，无法确认全部原话已处理，请重新查看。')
        status = 'resolved_skipped' if not proof['settled'] and not proof['skipped'] else 'resolved'
        changed = store.conn.execute("""UPDATE pipeline_pending_materials
            SET status=?,resolved_event_ids_json=?,updated_at=? WHERE id=? AND status='open'""",
            (status, encode(proof['event_ids']), now(), pending_id))
        _require(changed.rowcount == 1)
        return {'status': 'resolved', 'pending_id': pending_id, **proof}
