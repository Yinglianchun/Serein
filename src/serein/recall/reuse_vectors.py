"""Copy matching records between disposable indexes for aliases of the same model."""

from contextlib import closing
import json
import sqlite3

from .index import check_index, unit_vector


def _profile(conn):
    return dict(conn.execute("SELECT key,value FROM settings WHERE key IN ('embedding_profile','embedding_dimension')"))


def compatible_index(settings, candidates, profile, dimension):
    """Do not consider unpublished, unconfigured, or incompatible source indexes."""
    expected = {'embedding_profile': profile, 'embedding_dimension': dimension}
    for candidate in candidates:
        if candidate.resolve() == settings.index.resolve() or not (candidate.parent / 'ready.json').is_file():
            continue
        try:
            with closing(sqlite3.connect(candidate.resolve().as_uri() + '?mode=ro', uri=True)) as old:
                check_index(old)
                if {key: json.loads(value) for key, value in _profile(old).items()} == expected:
                    return candidate
        except (sqlite3.Error, ValueError):
            continue
    return None


def copy_vectors(settings, source, *, passages=False):
    """Only reuse rows with matching content stamps and, for passages, exact slices."""
    if source is None:
        return 0
    # The caller holds the index operation lock. The previous model's cache is read-only.
    with closing(sqlite3.connect(settings.index.resolve().as_uri() + '?mode=rw', uri=True)) as target, target:
        target.execute('ATTACH DATABASE ? AS prior', (source.resolve().as_uri() + '?mode=ro',))
        profile = _profile(target)
        old = dict(target.execute("SELECT key,value FROM prior.settings WHERE key IN ('embedding_profile','embedding_dimension')"))
        if not profile or {key: json.loads(value) for key, value in profile.items()} != {key: json.loads(value) for key, value in old.items()}:
            return 0
        dimension = json.loads(profile['embedding_dimension'])
        if passages:
            if not target.execute("SELECT 1 FROM prior.sqlite_master WHERE name='passages' AND type='table'").fetchone():
                return 0
            rows = target.execute("""
                SELECT p.document_id,p.ordinal,v.embedding
                FROM passages p
                JOIN prior.passages v ON v.document_id=p.document_id AND v.ordinal=p.ordinal
                    AND v.stamp=p.stamp AND v.start_offset=p.start_offset AND v.end_offset=p.end_offset AND v.text=p.text
                WHERE p.embedding IS NULL AND v.embedding IS NOT NULL AND v.dimension=?
            """, (dimension,))
            update = 'UPDATE passages SET embedding=?, dimension=? WHERE document_id=? AND ordinal=? AND embedding IS NULL'
        else:
            rows = target.execute("""
                SELECT d.id,v.embedding
                FROM documents d JOIN prior.documents old ON old.id=d.id AND old.stamp=d.stamp AND old.kind=d.kind
                JOIN prior.vectors v ON v.id=old.id
                LEFT JOIN vectors already ON already.id=d.id
                WHERE d.kind IN ('event','scene') AND already.id IS NULL AND v.dimension=?
            """, (dimension,))
            update = 'INSERT OR IGNORE INTO vectors(embedding,dimension,id) VALUES (?,?,?)'
        def records():
            for *keys, encoded in rows:
                try:
                    unit_vector(json.loads(encoded), dimension)
                except (ValueError, TypeError, OverflowError):
                    continue
                yield (encoded, dimension, *keys)
        return target.executemany(update, records()).rowcount
