"""Offline route settlement scaling. All originals, jobs and ledgers are synthetic.

Run this script from each checkout in turn. For a baseline that predates it,
copy just this script into that checkout's scripts directory. Timings exclude
fixture generation and DB copies. The synthetic skip plan avoids timing model
generation, transport, Event indexing or the progress sampler.
"""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from serein.bootstrap import initialize
from serein.compat.raw_archive import raw_archive
from serein.config import Settings
from serein.core.store import Store, encode
from serein.deployment import read_settings
from serein.extensions import pipeline as p, pipeline_recovery as recovery


async def router(role, request):
    assert role == 'track_router'
    key = request['active_tracks'][0]['track_id'] if request['active_tracks'] else 'new:1'
    return {'message_assignments': [
        {'source_message_id': m['id'], 'primary_track_ref': key,
         'context_track_refs': [], 'routing_role': 'primary_activity'} for m in request['messages']],
        'track_updates': [{'track_ref': key, 'subject': 'Offline benchmark',
                           'throughline': str(request['messages'][-1]['id']), 'status': 'active'}]}


async def seed(root, n, scenario):
    db = root / 'seed.db'
    settings = Settings(db, root / 'index.db', writable=True)
    initialize(settings)
    p.initialize(db)
    offset = 30 if scenario == 'offset' else 0
    span = n if scenario in ('single', 'dense') else 188
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    archive = raw_archive(settings)
    originals = [
        {'source_event_id': str(i), 'session_id': 'day', 'role': 'assistant' if i % 2 else 'user',
         'text': f'Plan {i:06}' if scenario == 'dense' else f'Plan {i}', 'created_at': (start + timedelta(
             minutes=21 * (i // span) if scenario == 'aligned' else 0)).isoformat()}
        for i in range(n + offset)]
    # Group only untimed fixture inserts into a single transaction.
    with closing(archive._connect()) as conn, conn, patch.object(
            archive, '_insert_event', lambda event: archive._insert_event_on_connection(conn, event)):
        for i in range(0, len(originals), 500):
            archive.ingest(originals[i:i+500], source='test')
    policy = read_settings(db)['pipeline']
    if scenario == 'dense':
        policy = {**policy, 'max_input_chars': 28 * len(originals[0]['text'])}
    scope = p.track_state.scope_for('test', 'day')
    with Store(db) as store:
        rows = [p.task_message(r) for r in store.conn.execute('SELECT * FROM raw_events ORDER BY id')]
        assert len(rows) == n + offset
        for i in range(0, len(rows), span):
            block = rows[i:i+span]
            tracks, ordinal = p.track_state.load_tracks(store, 'test', 'day', block[0]['id'], p.task_message)
            data = dict(contract=p.CONTRACT, runtime_revision=p.runtime_revision(), input_policy=policy,
                        scope=scope, day='2025-01-01', routing_messages=block, tracks=tracks,
                        next_track_ordinal=ordinal, recent=p._recent_context(store.conn, block[0]))
            batch = dict(id=f'route:synthetic-{i}', scope=scope, input_json=encode(data))
            store.conn.execute("INSERT INTO pipeline_batches(id,scope,input_json,status) "
                               "VALUES (:id,:scope,:input_json,'routing_only')", batch)
            await p._publish_routes(db, batch, data, router)
        store.conn.execute("INSERT INTO raw_processing SELECT id,'prior','settled' FROM raw_events WHERE id<=?",
                           (offset,))
    return db, offset


def measure(db, n, offset, warmup=False):
    counts = Counter()
    connect, replay = sqlite3.connect, recovery._frames

    class CountingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            counts['sql'] += 1
            result = super().execute(sql, *args, **kwargs)
            if sql.startswith('SELECT r.*,p.route_json FROM pipeline_routes'):
                def count_history():
                    for row in result:
                        counts['lookback_rows'] += 1
                        yield row
                return count_history()
            return result

    def frames(*args, **kwargs):
        result = replay(*args, **kwargs)
        counts['replays'] += 1
        counts['frames'] += len(result)
        counts['replayed_messages'] += sum(len(f['messages']) for f in result)
        return result

    seen = []
    with patch.object(sqlite3, 'connect', lambda *a, **kw: connect(*a, factory=CountingConnection, **kw)), \
            patch.object(recovery, '_frames', frames):
        start = perf_counter()
        while batch := p.new_batch(db, True):
            data = json.loads(batch['input_json'])
            try:
                result = p.cached_route_result(db, data)
            except p.RoutingRecoveryError as exc:
                if str(exc) != 'recorded route history cannot prove the frozen input range':
                    raise
                counts['held'] += 1
                break
            assert result and result['recovered_route_sources']
            p.save_routing_snapshot(db, batch, data, result)
            ids = [m['id'] for m in data['messages']]
            assert int(result['tracks'][0]['throughline']) <= ids[-1]
            component, = data['components']
            plan = dict(events=[], hard_skips=[], defer_source_message_ids=[], skip_source_message_ids=ids)
            assert p.settle(db, batch, data, result, [(component, plan, [])])['processed_originals'] == len(ids)
            seen.extend(ids)
            counts['batches'] += 1
            if warmup and counts['batches'] == 2:
                break
        seconds = perf_counter() - start
    if not warmup and not counts['held']:
        expected = list(range(1 + offset, 1 + offset + n))
        assert seen == expected, (len(seen), seen[:15], seen[-15:], sorted(set(expected) - set(seen))[:15])
    return dict(seconds=round(seconds, 4), settled=len(seen), **counts)


def probe(n, repeat):
    """Isolate aligned cut hints as one producer grows. Headers are not replay proofs."""
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript("""
            CREATE TABLE pipeline_batches(id TEXT PRIMARY KEY, scope TEXT, status TEXT);
            CREATE TABLE pipeline_jobs(id TEXT PRIMARY KEY, batch_id TEXT, role TEXT,
                request_json TEXT, output_json TEXT, UNIQUE(batch_id,role));
        """)
        recovery.initialize(conn)
        blocks = [list(range(i, min(i+40, n+1))) for i in range(1, n+1, 40)]
        for j, ids in enumerate(blocks):
            header = encode(dict(routing_frame=dict(source_message_ids=ids), payload='x' * 24000))
            conn.execute("INSERT INTO pipeline_jobs VALUES (?,'producer',?,?,NULL)",
                         (str(j), f'track_router:{j}', header))
        conn.executemany("INSERT INTO pipeline_route_provenance VALUES (?,'producer','{}')",
                         [(i,) for i in range(1, n+1)])
        steps = 0

        def tick():
            nonlocal steps
            steps += 100
            return 0

        conn.set_progress_handler(tick, 100)
        times, counts = [], []
        for r in range(repeat + 1):
            steps = 0
            start = perf_counter()
            assert not any(recovery._crosses_frame(conn, ids) for ids in blocks)
            if r:
                times.append(round(perf_counter() - start, 6))
                counts.append(steps)
        assert recovery._crosses_frame(conn, blocks[0][:-1])
        print(json.dumps(dict(scenario='probe', n=n, queries=len(blocks),
                              median_s=median(times), approx_vm_steps=median(counts),
                              samples_s=times)), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sizes', nargs='+', type=int, default=[1286, 2572, 5144])
    parser.add_argument('--scenario', choices=('offset', 'aligned', 'single', 'dense', 'probe'), default='offset')
    parser.add_argument('--repeat', type=int, default=3)
    args = parser.parse_args()
    for n in args.sizes:
        if n < 2 or n % 2 or args.repeat < 1:
            parser.error('use positive even sizes and at least one repeat')
        if args.scenario == 'probe':
            probe(n, args.repeat)
            continue
        with TemporaryDirectory(prefix='route-bench-') as directory:
            root = Path(directory)
            seed_db, offset = asyncio.run(seed(root, n, args.scenario))
            samples = []
            for r in range(args.repeat + 1):
                db = root / f'run-{r}.db'
                with closing(sqlite3.connect(seed_db)) as src, closing(sqlite3.connect(db)) as dst:
                    src.backup(dst)
                sample = measure(db, n, offset, warmup=r == 0)
                if r:
                    samples.append(sample)
                db.unlink()
            report = {k: median(s[k] for s in samples) for k in samples[0]}
            print(json.dumps(dict(scenario=args.scenario, n=n, median=report,
                                  samples_s=[s['seconds'] for s in samples])), flush=True)


if __name__ == '__main__':
    main()
