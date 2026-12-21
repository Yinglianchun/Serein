"""Persisted foreground-requested work, leased across HTTP/MCP processes."""
import asyncio
import json
import sqlite3
import time
from contextvars import ContextVar
from uuid import uuid4
from .core.store import Store, encode, is_sqlite_busy

ACTIVE=ContextVar('serein_work',default=None)
LEASE_SECONDS=60
INTERRUPTED_FILE_NOTE='整理中断，请重新点击“仅整理此文件”。'


def _get(store,key):
    row=store.conn.execute('SELECT value_json FROM background_state WHERE name=?',('work:'+key,)).fetchone()
    return json.loads(row[0]) if row else {'id':key,'status':'idle','stage':'idle','completed':0,'error':''}


def _save(store,key,value):
    store.conn.execute('INSERT INTO background_state VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value_json=excluded.value_json',('work:'+key,encode(value)))


def _recover(value):
    if value['status']=='running' and value.get('lease_until',0)<time.time():
        value.update(status='interrupted',error='后台任务已中断；已完成的步骤保留，点击继续可恢复。')
    return value


def status(database,key):
    with Store(database) as store,store.transaction(immediate=True):
        value=_recover(_get(store,key))
        if value['status']=='interrupted':
            if key=='pipeline' and (upload_id:=value.get('arguments',{}).get('upload_id')):
                _file_note(store,upload_id,INTERRUPTED_FILE_NOTE)
            _save(store,key,value)
        return value


def read_status(store,key):
    value=_get(store,key)
    if value['status']=='running' and _recover(value)['status']=='interrupted':
        # A heartbeat may have renewed the lease since this read.
        return status(store.path,key)
    return value


def _queue(value,arguments):
    value.pop('followup_arguments',None)
    if (arguments or {}).get('upload_id'):value.pop('batch_id',None)
    value.update(status='queued',stage='queued',error='',arguments=arguments or {},run_id=uuid4().hex,
                 result=None,updated_at=time.time(),stop_requested=False,completed=0,events=0,
                 job_id='',attempt=0,prompt_chars=0)
    if value['id'].startswith('import:'):
        value.update(entries_per_second=None,eta_seconds=None,remaining=None,sampled_batches=0)


def _file_note(store,upload_id,note):
    store.conn.execute('INSERT OR REPLACE INTO background_state VALUES (?,?)',
                       ('summary:'+upload_id,encode(note)))


def _finish_file(store,value,result):
    upload_id=value.get('arguments',{}).get('upload_id')
    if upload_id:
        note={'awaiting_agent':'等待 Agent 提交结果。','paused':'整理已暂停。','failed':'整理失败，请查看原话整理进度。',
              'needs_repair':'本文件的批次需要修复。','retained':'本文件有材料已留待后续处理。'}.get(result['status'])
        _file_note(store,upload_id,note or result.get('note') or '本次整理已结束，请查看原话整理进度。')
    if value.get('file_queue'):
        arguments=value['file_queue'].pop(0)
        followup=value.get('followup_arguments')
        _queue(value,arguments)
        if followup is not None:value['followup_arguments']=followup
        return True
    return False


def enqueue(database,key,arguments=None,*,followup_if_running=False):
    with Store(database) as store,store.transaction(immediate=True):
        if key.startswith('import:') and not store.conn.execute(
                'SELECT 1 FROM file_imports WHERE id=?',(key.removeprefix('import:'),)).fetchone():
            raise ValueError('找不到导入任务')
        value=_recover(_get(store,key))
        upload_id=(arguments or {}).get('upload_id') if key=='pipeline' else None
        if upload_id and not store.conn.execute("""SELECT 1 FROM file_imports f
                JOIN pipeline_import_boundaries b ON b.upload_id=f.id
                WHERE f.id=? AND f.cursor=f.total AND b.released=1""",(upload_id,)).fetchone():
            raise ValueError('这份文件已撤销或尚未放行，请刷新导入记录。')
        if value['status'] in ('queued','running'):
            if upload_id:
                if value.get('arguments')==arguments:return value
                queue=value.setdefault('file_queue',[])
                if arguments not in queue:
                    _file_note(store,upload_id,'仅整理此文件的请求已排队。')
                    queue.append(arguments)
                    _save(store,key,value)
                return {'id':key,'status':'queued','arguments':arguments}
            # Neither a scheduled tick nor a file-only pass covers an explicit
            # Continue. Keep one request behind the file queue, without widening it.
            active=value.get('arguments') or {}
            needs_continue=(key=='pipeline' and arguments=={'include_recent':True} and
                            (active.get('upload_id') or (value['status']=='running' and active=={'scheduled':True})))
            if needs_continue or (followup_if_running and (value['status']=='running' or value.get('arguments')!=arguments)):
                value['followup_arguments']=arguments or {}
                _save(store,key,value)
            return value
        if upload_id:
            _file_note(store,upload_id,'仅整理此文件的请求已排队。')
            if arguments in value.get('file_queue',[]):value['file_queue'].remove(arguments)
        _queue(value,arguments)
        _save(store,key,value)
        return value


def enqueue_image(database, message_id):
    """Archive only the source ID, never credentials, in the existing durable queue."""
    key = f'image:{int(message_id)}'
    with Store(database) as store, store.transaction(immediate=True):
        value = _get(store, key)
        if value['status'] != 'idle':
            return value
        value.update(status='queued', stage='queued', run_id=uuid4().hex,
                     arguments={'message_id': int(message_id)}, attempts=0,
                     updated_at=time.time(), next_attempt_at=0)
        _save(store, key, value)
        return value


_RECOVERABLE_IMAGES = """FROM background_state WHERE name LIKE 'work:image:%' AND (
    (json_extract(value_json,'$.status')='running' AND COALESCE(json_extract(value_json,'$.lease_until'),0)<?)
    OR json_extract(value_json,'$.status')='interrupted'
    OR (json_extract(value_json,'$.status')='failed' AND json_extract(value_json,'$.retryable')=1
        AND json_extract(value_json,'$.attempts')<4))"""


def recover_image_work(database):
    with Store(database) as store, store.transaction(immediate=True):
        rows = store.conn.execute('SELECT value_json ' + _RECOVERABLE_IMAGES, (time.time(),)).fetchall()
        for row in rows:
            value = _recover(json.loads(row[0]))
            if (value['status'] == 'interrupted'
                    or (value['status'] == 'failed' and value.get('retryable'))):
                if value.get('attempts', 0) < 4:
                    value.update(status='queued', run_id=uuid4().hex, lease_until=0)
                else:
                    value.update(status='failed', retryable=False)
                _save(store, value['id'], value)


def pause(database,key):
    with Store(database) as store,store.transaction(immediate=True):
        value=_recover(_get(store,key))
        if key=='pipeline':
            for item in value.pop('file_queue',[]):_file_note(store,item['upload_id'],'整理已暂停。')
            if value['status']=='queued':_finish_file(store,value,{'status':'paused'})
        if value['status']=='queued':value['status']='paused'
        elif value['status']=='running':value['stop_requested']=True
        _save(store,key,value)
        return value


def progress(**fields):
    active=ACTIVE.get()
    if not active:return
    database,key,run_id=active
    with Store(database) as store,store.transaction(immediate=True):
        value=_get(store,key)
        if value.get('run_id')==run_id and value['status']=='running':
            value.update(fields,updated_at=time.time())
            _save(store,key,value)


def failure_reason(error):
    import httpx
    from .timeout_diagnostics import timeout_reason
    reason=timeout_reason(error)
    if reason is not None:return reason
    if isinstance(error,httpx.HTTPStatusError):return f'上游返回 HTTP {error.response.status_code}，请检查模型配置。'
    if isinstance(error,httpx.HTTPError):return '无法连接上游模型，请检查地址和网络。'
    if isinstance(error,json.JSONDecodeError):return '模型返回了无法解析的 JSON，请重试当前阶段。'
    if isinstance(error,ValueError):return str(error)[:500]
    return f'任务未完成（{type(error).__name__}）；已完成的步骤保留。'


async def execute(database,key,operation,*,queued_id=None,scheduled=False):
    with Store(database) as store,store.transaction(immediate=True):
        value=_recover(_get(store,key))
        if queued_id and value.get('next_attempt_at', 0) > time.time():
            return {'status': 'waiting', 'task': value}
        if value['status']=='running' or (value['status']=='queued' and value.get('run_id')!=queued_id):
            return {'status':'busy','task':value}
        if queued_id and (value['status']!='queued' or value.get('run_id')!=queued_id):
            return {'status':'busy','task':value}
        # Never inherit another lease's request after interruption or restart.
        if key=='pipeline' and not queued_id:value.pop('followup_arguments',None)
        previous=dict(value)
        if key=='pipeline':
            if not queued_id:value['arguments']={'scheduled':True} if scheduled else {}
            if upload_id:=value.get('arguments',{}).get('upload_id'):
                _file_note(store,upload_id,'正在整理此文件。')
        run_id=queued_id or uuid4().hex
        value.update(status='running',run_id=run_id,lease_until=time.time()+LEASE_SECONDS,error='',
                     stage='starting',stop_requested=False,updated_at=time.time())
        _save(store,key,value)
    token=ACTIVE.set((database,key,run_id))
    async def heartbeat():
        while True:
            await asyncio.sleep(10)
            try:
                progress(lease_until=time.time()+LEASE_SECONDS)
            except sqlite3.Error as error:
                if not is_sqlite_busy(error):raise
                # Retry only renewal on the next beat. progress rechecks run_id and status.
    beat=asyncio.create_task(heartbeat())
    try:
        result=await operation()
        state=result.get('status')
        # Finish under the same lock used by enqueue so a request arriving while
        # a scheduled pass is returning cannot be overwritten or silently lost.
        with Store(database) as store,store.transaction(immediate=True):
            value=_get(store,key)
            if value.get('run_id')==run_id and value['status']=='running':
                if value.get('stop_requested') or state not in (
                        'current','processed','retained','settled_today','waiting_settlement_window','auto_paused'):
                    value.pop('followup_arguments',None)
                if key=='pipeline' and _finish_file(store,value,result):
                    _save(store,key,value)
                    return result
                followup=value.pop('followup_arguments',None)
                if followup is not None:
                    _queue(value,followup)
                elif state in ('current','settled_today','waiting_settlement_window','auto_paused') and previous['status'] not in ('queued','running'):
                    value=previous
                else:
                    value.update(result=result,status=state if state in ('awaiting_agent','paused','needs_repair','blocked','retry_wait') else 'completed',
                                 stage=state or 'completed',lease_until=0,updated_at=time.time(),
                                 error=str(result.get('reason','归线材料需要修复')) if state=='needs_repair' else '')
                _save(store,key,value)
        return result
    except asyncio.CancelledError:
        progress(status='interrupted',lease_until=0,error='服务已停止；已完成步骤保留，点击继续可恢复。')
        if key=='pipeline':status(database,key)
        raise
    except Exception as error:
        if key!='pipeline':
            progress(status='failed',lease_until=0,error=failure_reason(error))
            raise
        with Store(database) as store,store.transaction(immediate=True):
            value=_get(store,key)
            if value.get('run_id')==run_id:
                value.update(status='failed',lease_until=0,error=failure_reason(error))
                value.pop('followup_arguments',None)
                _finish_file(store,value,{'status':'failed'})
                _save(store,key,value)
        raise
    finally:
        beat.cancel();await asyncio.gather(beat,return_exceptions=True)
        ACTIVE.reset(token)


async def work(settings,key,arguments):
    if key.startswith('image:'):
        from .deployment import read_settings
        from .api.chat import transcribe_archived_images
        from .model_runtime import UpstreamError
        import httpx
        if not read_settings(settings.database)['features'].get('image_transcription_async'):
            return {'status': 'paused'}
        attempts = status(settings.database, key).get('attempts', 0) + 1
        progress(attempts=attempts, retryable=False)
        try:
            _text, receipt = await transcribe_archived_images(settings, arguments['message_id'])
            return receipt
        except Exception as error:
            retryable = isinstance(error, (TimeoutError, httpx.TransportError, json.JSONDecodeError))
            delay = 60 * 2 ** (attempts - 1)
            if isinstance(error, UpstreamError):
                retryable = error.response.status_code == 429 or error.response.status_code >= 500
                retry_after = error.response.headers.get('Retry-After', '')
                if retry_after.isdigit():
                    delay = max(delay, int(retry_after))
            elif isinstance(error, ValueError) and not retryable:
                retryable = str(error).startswith(('Image transcription returned', '图片转录', '每张输入图片', '空白转录'))
            progress(retryable=retryable, next_attempt_at=time.time()+delay)
            raise
    if key.startswith('legacy:'):
        from .legacy_migration.web import run as migrate
        batch=asyncio.create_task(asyncio.to_thread(migrate,settings,key.removeprefix('legacy:')))
        try:return await asyncio.shield(batch)
        except asyncio.CancelledError:
            pause(settings.database,key)
            await batch
            raise
    if key=='pipeline':
        from .extensions.pipeline import _advance
        events=0;deferred=0;skipped=0;protected=[];curator_omissions=[]
        # This worker is explicitly enqueued by Continue; scheduled_advance does
        # not set this flag. Recheck at most the first held batch per request.
        retry_repair=True;continued_batches=set()
        while True:
            if upload_id:=arguments.get('upload_id'):
                from .extensions.import_summary import advance_file
                result=await advance_file(settings.database,upload_id)
                if result['status']=='awaiting_agent':result['upload_id']=upload_id
            else:
                result=await _advance(settings.database,include_recent=arguments.get('include_recent',True),retry_repair=retry_repair)
            retry_repair=False
            events+=result.get('events',0)
            deferred+=result.get('deferred',0);skipped+=result.get('skipped',0)
            protected.extend(result.get('protected_deferrals',[]))
            batch_curator_omissions=result.get('curator_omission_deferrals',[])
            curator_omissions.extend(batch_curator_omissions)
            result={**result,'deferred':deferred,'skipped':skipped,'protected_deferrals':protected,
                    'curator_omission_deferrals':curator_omissions}
            progress(events=events)
            if result['status']=='retained' or (result['status']=='paused' and result.get('job_id')) or result['status']=='routed' or (result['status']=='needs_repair' and not result.get('blocked_scopes')):
                batch_id=result.get('batch_id') or result.get('job_id')
                if batch_id and batch_id not in continued_batches:
                    continued_batches.add(batch_id)
                    continue  # Try independent chats once per newly held/routed batch.
                return {**result,'events':events}  # Never spin on an unchanged hold.
            if result['status']!='processed':return {**result,'events':events}
            if not result.get('processed_originals',0):
                if batch_curator_omissions or result.get('retained_materials'):
                    continue  # Host-retained scope is excluded today; process other ready scopes.
                return {**result,'status':'current','events':events,'note':'本批需要后续上下文，原话仍待整理；不会反复请求同一批。'}
    from .imports import advance_import, DEFAULT_BATCH_SIZE, LARGE_BATCH_SIZE
    identifier=key.removeprefix('import:')
    batch_size=LARGE_BATCH_SIZE if arguments.get('large_batch') is True else DEFAULT_BATCH_SIZE
    seconds_per_entry=None;samples=0
    while True:
        started=time.monotonic()
        batch=asyncio.create_task(asyncio.to_thread(advance_import,settings,identifier,batch_size=batch_size))
        try:result=await asyncio.shield(batch)
        except asyncio.CancelledError:
            await batch  # finish the bounded disk batch before releasing its lease
            raise
        duration=time.monotonic()-started
        processed=result['batch_processed']
        if processed:
            current=duration/processed
            seconds_per_entry=current if seconds_per_entry is None else .3*current+.7*seconds_per_entry
            samples+=1
        remaining=result['total']-result['processed']
        eta=remaining*seconds_per_entry if samples>=3 else None
        progress(stage='importing',completed=result['processed'],total=result['total'],
                 failed=result['failed'],result=result,remaining=remaining,sampled_batches=samples,
                 entries_per_second=1/seconds_per_entry if seconds_per_entry else None,
                 eta_seconds=0 if not remaining else eta)
        if result['status']=='completed':return result
        if status(settings.database,key).get('stop_requested'):return {**result,'status':'paused'}


_WAITING_FILE = """FROM background_state WHERE name='work:pipeline'
    AND (json_extract(value_json,'$.status')='interrupted' OR
         (json_extract(value_json,'$.status')='running' AND json_extract(value_json,'$.lease_until')<?))
    AND NOT COALESCE(json_extract(value_json,'$.stop_requested'),0)
    AND json_extract(value_json,'$.arguments.upload_id')<>json_extract(value_json,'$.file_queue[0].upload_id')
    AND length(json_extract(value_json,'$.file_queue[0].upload_id'))>0"""


def _recover_waiting_file(database):
    """Only the next distinct file was queued but never claimed. Leave the interrupted one for manual resume."""
    with Store(database) as store,store.transaction(immediate=True):
        # A renewed lease, a pause or another worker taking the file wins.
        row=store.conn.execute('SELECT value_json '+_WAITING_FILE,(time.time(),)).fetchone()
        if not row:return
        value=json.loads(row[0])
        value.pop('followup_arguments',None)
        _finish_file(store,value,{'status':'interrupted','note':INTERRUPTED_FILE_NOTE})
        _save(store,'pipeline',value)


def poll_work(database):
    with Store(database, read_only=True) as store:
        needs_recovery = store.conn.execute('SELECT 1 ' + _RECOVERABLE_IMAGES + ' LIMIT 1', (time.time(),)).fetchone()
        if needs_recovery:
            # Recheck under the write lock: another worker may have renewed the lease.
            recover_image_work(database)
        if store.conn.execute('SELECT 1 '+_WAITING_FILE,(time.time(),)).fetchone():
            _recover_waiting_file(database)
        return [json.loads(row[0]) for row in store.conn.execute(
            "SELECT value_json FROM background_state WHERE name LIKE 'work:%' AND json_extract(value_json,'$.status')='queued'")]


async def run(settings):
    """Queued work survives page navigation; stale running work is explicitly resumable."""
    while True:
        try:
            queued = await asyncio.to_thread(poll_work, settings.database)
        except sqlite3.Error as error:
            if not is_sqlite_busy(error):
                raise
            # No lease claimed yet. Wait for the normal poll before reading again.
            queued = ()
        for value in queued:
            if value.get('next_attempt_at', 0) > time.time():
                continue
            try:
                await execute(settings.database,value['id'],lambda:work(settings,value['id'],value.get('arguments',{})),queued_id=value['run_id'])
            except Exception:
                pass  # The task's durable error is returned by the status endpoint.
        await asyncio.sleep(.5)
