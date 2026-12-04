"""Reconcile confirmed deletions in the index being used, without model calls.

The canonical database stays read-only. A small durable list of removed IDs
detects restoration of a database backup; incomplete restored coverage requires
the existing explicit preparation instead of silently losing those memories.
"""
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
import sqlite3
from threading import Lock

from ..core.reader import Reader
from .index import check_index, content_stamp, confirmed_deleted, remember_deleted, REMOVED_TABLE


_TABLES = {'terms': 'id', 'vectors': 'id', 'passages': 'document_id',
           'passage_owners': 'document_id', 'entity_observations': 'document_id',
           'documents': 'id'}
_REMOVED = REMOVED_TABLE
_states = OrderedDict()
_lock = Lock()


def _stat(path):
    row = path.stat()
    return row.st_dev, row.st_ino, row.st_size, row.st_mtime_ns


def _files(path):
    wal = Path(str(path) + '-wal')
    try:
        sidecar = _stat(wal)
    except FileNotFoundError:
        sidecar = None
    return _stat(path), sidecar


class _State:
    def __init__(self, database, index, identities):
        self.identities = identities
        self.connections = []
        try:
            for path in (database, index):
                self.connections.append(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True,
                    isolation_level=None, check_same_thread=False))
        except BaseException:
            self.close()
            raise
        self.token = None
        self.missing = False

    def versions(self):
        return tuple(conn.execute('PRAGMA data_version').fetchone()[0] for conn in self.connections)

    def close(self):
        for conn in self.connections:
            conn.close()


def _clear_cache():
    with _lock:
        for state in _states.values():
            state.close()
        _states.clear()


def close_monitors(database):
    database = Path(database).resolve()
    with _lock:
        for key in list(_states):
            if key[0] == database:
                _states.pop(key).close()


def _require_preparation(missing):
    if missing:
        from ..configured_models import EmbeddingPreparationRequired
        raise EmbeddingPreparationRequired(
            'Restored memories need index preparation. Prepare the selected embedding model '
            'in Settings, or rebuild the configured local index, before recall.')


def _batches(ids):
    ids = sorted(ids)
    for offset in range(0, len(ids), 400):
        yield ids[offset:offset + 400]


def _matches(conn, table, column, ids):
    found = set()
    for batch in _batches(ids):
        marks = ','.join('?' for _ in batch)
        found.update(row[0] for row in conn.execute(
            f'SELECT {column} FROM {table} WHERE {column} IN ({marks})', batch))
    return found


def _restored_missing(conn, store, tables, semantic):
    if _REMOVED not in tables:
        return False
    removed = {row[0] for row in conn.execute(f'SELECT id FROM {_REMOVED}')}
    live = set()
    for batch in _batches(removed):
        marks = ','.join('?' for _ in batch)
        live.update(row[0] for row in store.conn.execute(
            f"SELECT id FROM documents WHERE lifecycle!='deleted' AND id IN ({marks})", batch))
    dimension = conn.execute("SELECT value FROM settings WHERE key='embedding_dimension'").fetchone()
    for key in live:
        doc = store.read(key)
        row = conn.execute('SELECT stamp FROM documents WHERE id=?', (key,)).fetchone()
        if not doc or not row or row[0] != content_stamp(doc):
            return True
        if not semantic or doc['kind'] not in ('event', 'scene'):
            continue
        from .scene import evidence_text
        body = evidence_text(doc) if doc['kind'] == 'scene' else doc['body_md']
        if not body.strip():
            continue
        vector = conn.execute('SELECT dimension FROM vectors WHERE id=?', (key,)).fetchone()
        if vector and dimension and str(vector[0]) == dimension[0]:
            continue
        if 'passages' in tables:
            from .passages import full_coverage
            parts = conn.execute('SELECT start_offset,end_offset,text,embedding,dimension,stamp '
                                 'FROM passages WHERE document_id=?', (key,)).fetchall()
            if (parts and dimension and all(row[3] is not None and str(row[4]) == dimension[0]
                    and row[5] == content_stamp(doc) and doc['body_md'][row[0]:row[1]] == row[2]
                    for row in parts) and full_coverage(doc, [(row[0], row[1]) for row in parts])):
                continue
        return True
    return False


def _reconcile(database, index, *, writable, semantic):
    # mode=rw cannot create an artifact. Validating on this connection also lets
    # SQLite recover its own hot rollback journal after an interrupted cleanup.
    # The lock order matches refresh_index: index, then canonical read snapshot.
    with Reader(database) as reader, closing(sqlite3.connect(
            index.as_uri() + ('?mode=rw' if writable else '?mode=ro'), uri=True)) as conn:
        check_index(conn)
        conn.execute('BEGIN IMMEDIATE' if writable else 'BEGIN')
        reader.store.conn.execute('BEGIN')
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        victims = set()
        if writable:
            deleted = confirmed_deleted(reader.store)
            remember_deleted(conn, deleted)
            if deleted:
                tables.add(_REMOVED)
            for table, column in _TABLES.items():
                if table in tables:
                    victims.update(_matches(conn, table, column, deleted))
            if victims:
                for table, column in _TABLES.items():
                    if table in tables:
                        for batch in _batches(victims):
                            marks = ','.join('?' for _ in batch)
                            conn.execute(f'DELETE FROM {table} WHERE {column} IN ({marks})', batch)
        missing = _restored_missing(conn, reader.store, tables, semantic)
        conn.commit()
        return len(victims), missing


def reconcile_deleted(settings):
    """Clean only this configured index; never enumerate model directories.

    Long-lived read-only monitors make data_version meaningful across calls.
    Ordinary unchanged recalls do no lifecycle/table scans. File identities and
    metadata additionally invalidate caches after index/database replacement.
    No durable progress watermark can hide work after a crash or backup rollback.
    """
    if settings.index is None or not settings.index.is_file():
        return {'removed': 0, 'checked': False}
    database, index = settings.database.resolve(), settings.index.resolve()
    if not settings.writable:
        # Read-only callers own no background maintenance lifecycle. Do not
        # retain handles that would prevent replacing/deleting files on Windows.
        _, missing = _reconcile(database, index, writable=False, semantic=bool(settings.embedding))
        _require_preparation(missing)
        return {'removed': 0, 'checked': True}
    key = (database, index, settings.writable, bool(settings.embedding))
    with _lock:
        files = (_files(database), _files(index))
        identities = tuple(row[0][:2] for row in files)
        state = _states.get(key)
        if state is not None and state.identities != identities:
            _states.pop(key).close()
            state = None
        if state is None:
            state = _states[key] = _State(database, index, identities)
        _states.move_to_end(key)
        while len(_states) > 8:
            _states.popitem(last=False)[1].close()
        # Pin the pre-scan versions. A concurrent canonical commit must trigger
        # another pass, even when it arrives just before this pass commits.
        try:
            versions = state.versions()
        except sqlite3.OperationalError:
            # A read-only monitor cannot recover a hot rollback journal. Do
            # not leave a successful cache entry for an interrupted operation.
            _states.pop(key)
            state.connections.pop().close()
            try:
                version = state.versions()[0]
                removed, missing = _reconcile(database, index, writable=settings.writable,
                                               semantic=bool(settings.embedding))
                if state.versions()[0] != version or _stat(database)[:2] != identities[0]:
                    raise ValueError('Memory changed during index maintenance; retry recall')
                state.missing = missing
                checked = True
            finally:
                state.close()
        else:
            token = (files, versions)
            checked = token != state.token
            removed = 0
            if checked:
                removed, missing = _reconcile(database, index, writable=settings.writable,
                                               semantic=bool(settings.embedding))
                # Never approve an incomplete restored snapshot after a
                # canonical writer committed during maintenance. Retry on the
                # next request; no provider request has started at this point.
                if state.versions()[0] != versions[0] or _stat(database)[:2] != identities[0]:
                    state.token = None
                    raise ValueError('Memory changed during index maintenance; retry recall')
                state.token, state.missing = token, missing
        _require_preparation(state.missing)
        return {'removed': removed, 'checked': checked}
