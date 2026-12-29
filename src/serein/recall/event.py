"""Event evidence and time rules; no Scene cue or emotional weighting."""

from datetime import date


def memory_date(document):
    metadata = document["metadata"]
    value = metadata.get("local_date") or metadata.get("date")
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def duplicate_events(reader, documents, delivered_ids):
    """Only collapse selected Events with identical evidence and a matching title or body."""
    events = [doc for doc in documents if doc['kind'] == 'event']
    if len(events) < 2:
        return set()
    # An already delivered winner also covers its duplicate in this selection.
    events.sort(key=lambda doc: 'event:' + doc['id'] not in delivered_ids)
    seen, duplicates = set(), set()
    for doc in events:
        sources = frozenset(row[0] for row in reader.store.conn.execute(
            'SELECT source_id FROM evidence_bindings WHERE document_id=? AND active=1', (doc['id'],)))
        if not sources:
            continue
        keys = {(sources, field, doc[field].strip()) for field in ('title', 'body_md') if doc[field].strip()}
        if keys & seen:
            duplicates.add(doc['id'])
        else:
            seen.update(keys)
    return duplicates


def annotate(hit):
    document = hit["object"]["document"]
    return {**hit, "time": {"event_date": memory_date(document), "recorded_at": document["created_at"],
                            "note": "Original event date is distinct from record creation; relative prose dates are historical."}}
