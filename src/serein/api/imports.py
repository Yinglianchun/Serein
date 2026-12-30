from fastapi import APIRouter, Body, Request, HTTPException
from functools import partial
import anyio
from anyio import to_process
from pydantic import BaseModel, Field
from typing import Literal
import json
from ..imports import stage, list_imports, initialize_imports, release_imported_originals, undo_import
from ..core.store import Store
from ..work_tasks import enqueue, read_status, status, pause


def routes(settings,auth):
    router=APIRouter(dependencies=auth)
    class Upload(BaseModel):
        filename: str = Field(min_length=1,max_length=250)
        content: str = Field(min_length=1,max_length=32_000_000)
        mode: Literal['auto','conversation','operit'] = 'auto'
        tagging: bool = True

    class ImportOptions(BaseModel):
        large_batch: bool = Field(default=False,strict=True)

    @router.post('/v1/imports/preview')
    def preview(body:Upload):
        return stage(settings.database,body.content,body.filename,body.mode,body.tagging)

    @router.post('/v1/imports/inspect')
    async def inspect_file(body:Upload,request:Request):
        # Parsing large single JSON values cannot be interrupted inside json.loads.
        # A disconnected preview can stop its parser without stopping the API process.
        result=None
        async with anyio.create_task_group() as group:
            async def watch_disconnect():
                while not await request.is_disconnected():
                    await anyio.sleep(.2)
                group.cancel_scope.cancel()
            group.start_soon(watch_disconnect)
            try:
                result=await to_process.run_sync(partial(stage,inspect_only=True),settings.database,
                    body.content,body.filename,body.mode,body.tagging,cancellable=True)
            except ValueError as exc:
                result=exc
            finally:
                group.cancel_scope.cancel()
        if isinstance(result,ValueError):raise result
        if result is None:raise HTTPException(499,'已取消识别')
        return result

    @router.post('/v1/imports/{identifier}/undo-preview')
    def preview_undo(identifier:str):
        return undo_import(settings.database,identifier)

    @router.post('/v1/imports/{identifier}/undo')
    def undo(identifier:str,body:dict):
        if body.get('confirm')!=identifier or not isinstance(body.get('preview'),dict):
            raise ValueError('请核对这份文件的撤销范围后确认。')
        return undo_import(settings.database,identifier,expected=body['preview'])

    @router.get('/v1/imports')
    def listing(selected:str|None=None):
        entries=list_imports(settings.database,selected)
        with Store(settings.database,read_only=True) as store:
            boundaries=dict(store.conn.execute("""
                SELECT upload_id,released FROM pipeline_import_boundaries
                WHERE upload_id IN (SELECT value FROM json_each(?))""",
                (json.dumps([entry['id'] for entry in entries]),)))
            # One grouped count per poll, only for released files on this page.
            released=[key for key,value in boundaries.items() if value]
            protected=dict(store.conn.execute("""
                SELECT json_extract(r.metadata_json,'$.import_upload_id') AS upload_id,count(*)
                FROM raw_processing p JOIN raw_events r ON r.id=p.raw_id
                WHERE p.outcome='auto_boundary' AND upload_id IN (SELECT value FROM json_each(?))
                GROUP BY upload_id""",(json.dumps(released),))) if released else {}
            summaries={key:json.loads(note) for key,note in store.conn.execute(
                "SELECT name,value_json FROM background_state WHERE name IN (SELECT 'summary:'||value FROM json_each(?))",
                (json.dumps(released),))}
            for entry in entries:
                entry['summary_note']=summaries.get('summary:'+entry['id'])
                entry['auto_boundary_originals']=protected.get(entry['id'],0)
                entry['task']=read_status(store,'import:'+entry['id'])
                choice=store.conn.execute('SELECT value_json FROM background_state WHERE name=?',('import-choice:'+entry['id'],)).fetchone()
                entry['summary_choice']=json.loads(choice[0])['choice'] if choice else None
                entry['event_boundary_active']=boundaries.get(entry['id'])==0
            tags={row['status']:row['n'] for row in store.conn.execute('SELECT status,COUNT(*) n FROM import_tag_jobs GROUP BY status')}
            failures=[dict(row) for row in store.conn.execute("SELECT document_id,error FROM import_tag_jobs WHERE status='failed' LIMIT 20")]
        return {'items':entries,'tagging':tags,'tagging_errors':failures}

    @router.post('/v1/imports/{identifier}/continue')
    def proceed(identifier:str,body:ImportOptions|None=Body(default=None)):
        initialize_imports(settings.database)
        return enqueue(settings.database,'import:'+identifier,{'large_batch':body.large_batch if body else False})

    @router.post('/v1/imports/{identifier}/pause')
    def stop(identifier:str):
        return pause(settings.database,'import:'+identifier)

    @router.post('/v1/imports/{identifier}/include-in-events')
    def include_in_events(identifier:str):
        return release_imported_originals(settings.database,identifier)

    @router.post('/v1/imports/{identifier}/summarize')
    def summarize_import(identifier:str):
        receipt=release_imported_originals(settings.database,identifier)
        if receipt['originals']:
            receipt['task']=enqueue(settings.database,'pipeline',{'include_recent':True,'upload_id':receipt['upload_id']})
        return receipt

    @router.post('/v1/imports/{identifier}/skip-summary')
    def skip_import_summary(identifier:str):
        return release_imported_originals(settings.database,identifier,skip=True)

    @router.get('/v1/pipeline/status')
    def pipeline_status():
        value=status(settings.database,'pipeline')
        from ..extensions.pipeline_pending import initialize as initialize_pending,retain_legacy_batches
        with Store(settings.database) as store,store.transaction(immediate=True):
            initialize_pending(store.conn)
            if value['status'] not in ('queued','running') and store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_batches'").fetchone():
                retain_legacy_batches(store.conn)
                job_id=value.get('job_id') or (value.get('result') or {}).get('job_id')
                if job_id and value['status'] in ('awaiting_agent','interrupted'):
                    job=store.conn.execute('SELECT b.status FROM pipeline_jobs j JOIN pipeline_batches b ON b.id=j.batch_id WHERE j.id=?',(job_id,)).fetchone()
                    if job and job['status'] not in ('pending','routing_only'):
                        value.update(status='idle',stage='idle',job_id='',result=None)
        from ..deployment import read_settings, configured_models
        config=read_settings(settings.database)
        value['execution_mode']=config['pipeline']['execution_mode']
        if value['execution_mode']!='agent':
            known={item['id'] for item in configured_models(config)}
            value['unassigned_roles']=[role for role in ('track_router','event_curator','event_writer')
                                       if config['assignments'].get(role) not in known]
        else:
            value['unassigned_roles']=[]
        from ..image_transcription import initialize_failures
        with Store(settings.database) as store:initialize_failures(store.conn)
        if value.get('stage')=='event_evidence':
            value.update(status='idle',stage='idle',result=None,job_id='',error='旧证据整理阶段已撤掉，继续整理会进入下一阶段。')
        with Store(settings.database,read_only=True) as store:
            value['auto_boundary_originals']=(store.conn.execute(
                "SELECT count(*) FROM raw_processing WHERE outcome='auto_boundary'").fetchone()[0]
                if store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='raw_processing'").fetchone() else 0)
            if store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_batches'").fetchone():
                value['paused_batches']=[json.loads(row[0]) for row in store.conn.execute("SELECT result_json FROM pipeline_batches WHERE status='paused_failure' ORDER BY rowid")]
                from ..extensions.pipeline import scope_holds
                value['blocked_scopes']=scope_holds(settings.database)
            value['failed_images']=[dict(row) for row in store.conn.execute(
                'SELECT sha256,failures,error FROM pipeline_image_failures WHERE failures>=3 ORDER BY updated_at DESC')]
            quiet=value['status']=='completed' and value.get('stage') in ('settled_today','waiting_settlement_window')
            if (value['status']=='idle' or quiet) and store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_jobs'").fetchone():
                row=store.conn.execute("SELECT j.*,json_extract(b.input_json,'$.summary_upload_id') AS summary_upload_id FROM pipeline_jobs j JOIN pipeline_batches b ON b.id=j.batch_id WHERE b.status='pending' AND j.output_json IS NULL AND json_extract(j.request_json,'$.role')!='event_evidence' ORDER BY j.rowid LIMIT 1").fetchone()
                if row:
                    from ..deployment import task_model, read_settings
                    request=json.loads(row['request_json'])
                    ready=read_settings(settings.database)['pipeline']['execution_mode']=='agent' or not task_model(settings.database,request['role'])
                    task={'status':'awaiting_agent','job_id':row['id'],'role':request['role'],'request':request}
                    if row['summary_upload_id']:task['upload_id']=row['summary_upload_id']
                    value.update(status='awaiting_agent' if ready else 'interrupted',stage=request['role'],
                        job_id=row['id'],batch_id=row['batch_id'],result=task if ready else None,
                        completed=store.conn.execute("SELECT count(*) FROM pipeline_jobs WHERE batch_id=? AND output_json IS NOT NULL AND json_extract(request_json,'$.role')!='event_evidence'",(row['batch_id'],)).fetchone()[0],
                        error='' if ready else '发现尚未完成的整理阶段，可点击继续；旧版本未保存的错误返回无法还原。')
            value['attempts']=[dict(row) for row in store.conn.execute(
                '''SELECT a.id,a.attempt,a.created_at,a.error,a.model,a.prompt_chars,length(a.output_text) output_chars,j.batch_id,j.role
                   FROM pipeline_attempts a LEFT JOIN pipeline_jobs j ON j.id=a.job_id
                   WHERE a.job_id=? AND a.error<>'curator_omission_retry_reset' ORDER BY a.id DESC LIMIT 5''',
                (value.get('job_id') or (value.get('result') or {}).get('job_id',''),))] if store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_attempts'").fetchone() else []
        if value.get('blocked_scopes') and value['status'] in ('idle','completed'):
            value.update(status='blocked',stage='blocked')
        from ..extensions.pipeline_pending import entries,recover_runs
        with Store(settings.database) as store:
            recover_runs(store.conn,value['status'])
            value['pending_materials']=entries(store.conn) if store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_batches'").fetchone() else []
        return value

    @router.get('/v1/pipeline/pending/{pending_id}')
    def pending_detail(pending_id:int):
        from ..extensions.pipeline_pending import detail
        from ..extensions.pipeline_recovery import preview_ignore_units
        from ..extensions.pending_resolution import preview
        item=detail(settings.database,pending_id)
        if resolution:=preview(settings.database,item):
            item['resolution']=resolution
        elif units:=preview_ignore_units(settings.database,item):
            item['ignore_units']=units
        return item

    @router.post('/v1/pipeline/resolve-pending')
    def resolve_pending(body:dict):
        from ..extensions.pending_resolution import resolve
        return resolve(settings.database,body.get('pending_id'),body.get('revision'),body.get('confirm'))

    @router.post('/v1/pipeline/resume-pending')
    async def resume_pending(body:dict):
        from ..extensions.pipeline_pending import resume
        from ..work_tasks import execute
        pending_id=body.get('pending_id');replan=body.get('replan',False)
        if type(pending_id) is not int or type(replan) is not bool:raise ValueError('待办编号与重新切分选项无效')
        if body.keys()-{'pending_id','replan'}:
            from ..extensions.pipeline_recovery import _rebuild
            ids=body.get('ignore_source_ids')
            if (body.keys()-{'pending_id','batch_id','ignore_source_ids','confirm','replan'} or replan
                    or body.get('confirm')!='IGNORE_PIPELINE_ORIGINALS'
                    or not isinstance(body.get('batch_id'),str) or not body['batch_id']
                    or not isinstance(ids,list) or not ids or any(type(i) is not int or i<1 for i in ids)
                    or len(set(ids))!=len(ids)):
                raise ValueError('请核对本次要忽略的问答并明确确认')
            async def ignore():
                return _rebuild(settings.database,body['batch_id'],recovery_action='ignore',
                                resume_pending_id=pending_id,ignore_source_ids=ids)
            return await execute(settings.database,'pipeline',ignore)
        async def operation():return resume(settings.database,pending_id,replan=replan)
        return await execute(settings.database,'pipeline',operation)

    @router.post('/v1/pipeline/retry-batch')
    async def retry_pipeline_batch(body:dict):
        from ..work_tasks import execute
        from ..extensions.pipeline import retry_batch
        async def retry():return retry_batch(settings.database,body.get('batch_id'))
        return await execute(settings.database,'pipeline',retry)

    @router.post('/v1/pipeline/restore-auto-boundary')
    async def restore_pipeline_auto_boundary(body:dict):
        from ..work_tasks import execute
        from ..extensions.pipeline import restore_auto_boundary
        async def restore():return restore_auto_boundary(settings.database,body.get('confirm'))
        return await execute(settings.database,'pipeline',restore)

    @router.post('/v1/pipeline/retry-image')
    async def retry_image(body:dict):
        from ..work_tasks import execute
        from ..image_transcription import retry_failed_image
        from ..extensions.pipeline import initialize
        async def retry():
            initialize(settings.database)
            return retry_failed_image(settings.database,body.get('sha256'))
        return await execute(settings.database,'pipeline',retry)

    @router.get('/v1/pipeline/attempts/{attempt_id}')
    def pipeline_attempt(attempt_id:int):
        with Store(settings.database,read_only=True) as store:
            if not store.conn.execute("SELECT 1 FROM sqlite_master WHERE name='pipeline_attempts'").fetchone():raise ValueError('找不到这次模型返回')
            row=store.conn.execute('SELECT * FROM pipeline_attempts WHERE id=?',(attempt_id,)).fetchone()
        if row is None:raise ValueError('找不到这次模型返回')
        return dict(row)

    @router.post('/v1/pipeline/rebuild')
    async def pipeline_rebuild(body:dict):
        from ..extensions.pipeline_recovery import rebuild
        return await rebuild(settings.database,body.get('batch_id'),body.get('confirm'))

    @router.post('/v1/pipeline/recovery-preview')
    def pipeline_recovery_preview(body:dict):
        from ..extensions.pipeline_recovery import recovery_preview
        return recovery_preview(settings.database,body.get('batch_id'),body.get('max_input_chars'))

    @router.post('/v1/pipeline/skip-batch')
    async def pipeline_skip_batch(body:dict):
        from ..extensions.pipeline_recovery import recover_batch
        return await recover_batch(settings.database,body.get('batch_id'),'skip',body.get('confirm'),
                                   deferred_revision=body.get('deferred_revision'))

    @router.post('/v1/pipeline/rebatch')
    async def pipeline_rebatch(body:dict):
        from ..extensions.pipeline_recovery import recover_batch
        return await recover_batch(settings.database,body.get('batch_id'),'rebatch',body.get('confirm'),body.get('max_input_chars'))

    @router.post('/v1/pipeline/next')
    def pipeline_next(body:dict):
        if type(body.get('include_recent',True)) is not bool:raise ValueError('include_recent must be boolean')
        return enqueue(settings.database,'pipeline',{'include_recent':body.get('include_recent',True)})

    @router.post('/v1/imports/retry-tagging')
    def retry(body:dict | None=Body(default=None)):
        initialize_imports(settings.database)
        limit=(body or {}).get('limit')
        if limit is not None and (type(limit) is not int or not 1<=limit<=10000):raise ValueError('重试数量必须为 1 至 10000')
        with Store(settings.database) as store:
            count=store.conn.execute("UPDATE import_tag_jobs SET status='pending' WHERE document_id IN "
                "(SELECT document_id FROM import_tag_jobs WHERE status='failed' ORDER BY rowid LIMIT ?)",
                (-1 if limit is None else limit,)).rowcount
        return {'queued':count}
    return router
