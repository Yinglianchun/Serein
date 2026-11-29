"""Persistent changed-owner queue; provider failures leave work pending."""

from .index_safety import guarded_index, IndexBlocked
import logging
import threading

from ..core.store import Store
from .index import refresh_index
from .vectors import fill_vectors
from .passages import fill_passages, prepare_passages
from .entities import rebuild_entities
from .policy import RecallPolicy


@guarded_index
def update_pending(settings, *, client=None):
    from ..configured_models import EmbeddingPreparationRequired, effective_settings, recall_settings
    policy=RecallPolicy.from_config(recall_settings(settings))
    with Store(settings.database,read_only=True) as store:
        rows=store.conn.execute('SELECT * FROM index_outbox ORDER BY sequence LIMIT ?',
                               (500 if policy.index_catch_up else 100,)).fetchall()
    if not rows:
        return {'status':'current','updated':0}
    try:
        effective = effective_settings(settings)
    except EmbeddingPreparationRequired:
        return {'status': 'waiting_for_preparation', 'updated': 0}
    ids={row['document_id'] for row in rows}
    from .passage_layouts import prepare_layouts
    prepare_layouts(settings, ids)
    settings = effective
    refresh_index(settings.database,settings.index,ids)
    prepare_passages(settings, document_ids=ids)
    if settings.embedding or client is not None:
        fill_vectors(settings,document_ids=ids,client=client,with_coverage=False)
        if RecallPolicy.from_config(settings.recall).passages_enabled:
            fill_passages(settings,document_ids=ids,client=client,with_coverage=False)
    from ..compat.entity_scope import update_scope
    entities=update_scope(settings)
    rebuild_entities(settings,legacy_rows=entities,document_ids=ids)
    from ..deployment import task_model
    if settings.embedding and settings.background.get('germany_config_file') and settings.recall.get('germany_policy_file') and not task_model(settings.database,'operit_tagging'):
        import asyncio
        from .legacy_indexes import refresh
        report=asyncio.run(refresh(settings))
        # Failed cue bindings have their own durable attempt record. The other
        # index updates succeeded, so retaining this outbox would poll forever.
    with Store(settings.database) as store:
        # Writes received during model requests stay queued for the next cycle.
        store.conn.execute('DELETE FROM index_outbox WHERE sequence<=?',(rows[-1]['sequence'],))
        remaining=store.conn.execute('SELECT count(*) FROM index_outbox').fetchone()[0]
    return {'status':'updated','updated':len(ids),'remaining':remaining,'catch_up':policy.index_catch_up}


class IndexWorker:
    def __init__(self,settings):
        self.settings=settings
        self.stop=threading.Event()
        self.thread=threading.Thread(target=self.run,name='serein-index',daemon=True)

    def run(self):
        while not self.stop.is_set():
            delay=5
            try:
                result=update_pending(self.settings, background_poll=True)
                if result.get('catch_up') and result.get('remaining',0):delay=.1
            except IndexBlocked:
                pass  # Durable pause/backoff/busy state is exposed in Settings.
            except Exception:
                logging.getLogger(__name__).warning('Index update deferred; inspect persisted index status')
            self.stop.wait(delay)
