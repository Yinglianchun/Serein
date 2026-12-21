"""Explicit file imports, with durable progress and original-content preservation.

Format/UUID contracts were checked against import_memory.py at ad60c5a.
This adapter uses the public raw archive and Scene store, never the old dehydrator.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .core.store import Store, Conflict, digest, encode, now
from .deployment import identity
from .compat.germany.raw_events import RawEventStore, strip_raw_client_context

DEFAULT_BATCH_SIZE=25
LARGE_BATCH_SIZE=250
MAX_BATCH_CHARS=1_000_000


def first_id(*values):
    return next((str(value) for value in values if value is not None and value!=''),None)


def timestamp(value, fallback):
    if value in (None,''):return fallback
    if isinstance(value,(int,float)) or (isinstance(value,str) and re.fullmatch(r'\d+(?:\.\d+)?',value)):
        try:
            numeric=float(value)
            return datetime.fromtimestamp(numeric/1000 if numeric>100_000_000_000 else numeric,timezone.utc).isoformat()
        except (OSError, OverflowError, ValueError):
            raise ValueError('导出文件中的时间戳超出有效日期范围。') from None
    parsed=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).isoformat()


def text_content(value):
    if isinstance(value,str):return value
    if isinstance(value,dict):
        if isinstance(value.get('text'),str):return value['text']
        return text_content(value.get('parts',[]))
    if isinstance(value,list):return '\n'.join(part for item in value if (part:=text_content(item)))
    return ''


def markdown_messages(text,names):
    labels={name.lower():'user' for name in ('user','human','me','用户','人类','我',names['user_name'])}
    labels.update({name.lower():'assistant' for name in ('assistant','ai','claude','chatgpt','gpt','deepseek','助手',names['ai_name'])})
    pattern=re.compile(r'^\s*(?:>\s*)?(?:[-*+](?!\*)\s*)?(?:#{1,6}\s*)?(?P<bold>\*\*)?(?P<label>[^:：\n]+?)\s*[:：](?P<body>.*)$')
    fence_pattern=re.compile(r'^\s*(`{3,}|~{3,})(.*)$')
    result=[];role='user';parts=[];fence=''
    def flush():
        content='\n'.join(parts)
        if content.strip():result.append({'role':role,'content':content})
    for line in text.splitlines():
        match=pattern.match(line) if not fence else None
        label=match['label'].strip().strip('*').lower() if match else ''
        if label in labels:
            flush()
            role=labels[label]
            parts=[]
            line=match['body']
            if match['bold'] and not match['label'].endswith('**'):
                line=line.removeprefix('**')
            line=line.lstrip()
        parts.append(line)
        marker=fence_pattern.match(line)
        if marker:
            run, trailing=marker.groups()
            if not fence:
                fence=run
            elif run.startswith(fence) and not trailing.strip():
                fence=''
    flush()
    return result


def aru_markdown(text):
    """An Aru export marks each turn with a rule and a dated speaker heading."""
    text=text.replace('\r\n','\n')
    header=re.match(r'# ([^\n]*)\n(?:[ \t]*\n)*> 由 Aru 导出于[:：][^\n]*(?:\n|$)',text)
    if not header:return None
    lines=text[header.end():].split('\n')
    messages=[];start=0;fence=None
    def finish(end):
        # Drop only Aru's separator lines, retaining indentation and Markdown.
        if start<end and lines[end-1]=='':end-=1
        messages[-1]['content']='\n'.join(lines[start:end])
    for i,line in enumerate(lines):
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):fence=None
            continue
        opened=re.match(r' {0,3}(`{3,}|~{3,})',line)
        if opened:
            fence=opened[1]
            continue
        if re.match(r'> 由 Aru 导出于[:：]',line):
            raise ValueError('同一文件中有多份 Aru 导出，请按会话分别选择 Markdown 文件')
        if line!='---':continue
        j=i+1
        while j<len(lines) and not lines[j].strip():j+=1
        if j==len(lines) or not lines[j].startswith('## ') or ' · ' not in lines[j]:continue
        speaker,_,sent=lines[j][3:].rpartition(' · ')
        speaker=speaker.strip();sent=sent.strip()
        if not re.match(r'\d{4}-',sent):continue  # Ordinary Markdown subheading.
        try:
            if not speaker or 'T' not in sent:raise ValueError
            datetime.fromisoformat(sent)
        except ValueError:
            raise ValueError(f'Aru 第 {len(messages)+1} 条消息缺少发言人或时间格式错误，未开始导入') from None
        if messages:finish(i)
        elif any(part.strip() for part in lines[:i]):
            raise ValueError('Aru 第一条消息前有无法识别的内容，请检查导出格式')
        role={'你':'user','系统':'system','工具':'tool','system':'system','tool':'tool'}.get(speaker.lower(),'assistant')
        messages.append({'role':role,'speaker':speaker,'timestamp':sent})
        start=j+1
        if start<len(lines) and lines[start]=='':start+=1
    if not messages:raise ValueError('Aru 导出中找不到带发言人和时间的消息，请检查导出格式')
    finish(len(lines))
    return {'title':header[1],'messages':messages}


def chatgpt_messages(conversation):
    mapping=conversation['mapping']
    if not isinstance(mapping,dict):raise ValueError('ChatGPT mapping 必须是对象')
    head=conversation.get('current_node')
    if not head:
        parents={node['parent'] for node in mapping.values()
                 if isinstance(node,dict) and isinstance(node.get('parent'),str)}
        leaves=[key for key in mapping if key not in parents]
        if len(leaves)!=1:raise ValueError('ChatGPT 有多个分支但没有 current_node，无法确定要导入的对话分支')
        head=leaves[0]
    chain=[];seen=set()
    while head:
        if not isinstance(head,str) or head in seen or not isinstance(mapping.get(head),dict):
            raise ValueError('ChatGPT 对话分支损坏，请检查导出文件中的节点和父节点。')
        seen.add(head);node=mapping[head]
        message=node.get('message')
        if message is not None:
            if not isinstance(message,dict):raise ValueError('ChatGPT 对话节点中的消息必须是对象。')
            if message:chain.append({**message,'id':message.get('id') or head})
        head=node.get('parent')
    return list(reversed(chain))


def parse_file(content,filename,names,mode='auto',stamp=None):
    stamp=stamp or now();source_hash=digest(content);warnings=[]
    extension=Path(filename).suffix.lower()
    stripped=content.lstrip('\ufeff \r\n\t')
    aru=None
    if extension=='.jsonl':
        data=[]
        for number,line in enumerate(content.removeprefix('\ufeff').splitlines(),1):
            if not line.strip():continue
            try:data.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f'JSONL 第 {number} 行、第 {exc.colno} 列格式错误：{exc.msg}') from None
    elif extension=='.json' or stripped.startswith(('{','[')):
        try:data=json.loads(stripped)
        except ValueError as exc:raise ValueError('JSON 格式错误：'+str(exc)) from None
    elif extension in ('.md','.txt',''):
        aru=aru_markdown(stripped)
        data=aru or {'messages':markdown_messages(content,names)}
        if aru:warnings.append('Aru 导出没有会话和消息 ID。追加、裁剪或修改后再导入，可能重复归档已有原话。')
    else:raise ValueError('支持 .json、.jsonl、.md、.txt 文件')
    is_operit=isinstance(data,dict) and isinstance(data.get('memories'),list) and (
        'exportDate' in data or 'links' in data or any(isinstance(row,dict) and 'uuid' in row for row in data['memories']))
    if mode=='operit' and not is_operit:raise ValueError('文件不是 Operit 记忆备份')
    if is_operit:
        if mode=='conversation':raise ValueError('这是 Operit 记忆库，请选择自动识别或 Operit')
        entries=[]
        for index,row in enumerate(data['memories']):
            if not isinstance(row,dict) or not isinstance(row.get('content'),str) or not row['content'].strip():
                raise ValueError(f'Operit 第 {index+1} 条缺少正文，未开始导入')
            uuid=str(row.get('uuid') or '').strip()
            key='operit_'+digest(uuid or encode([row.get('title'),row['content'],row.get('createdAt')]))[:32]
            created=timestamp(row.get('createdAt'),stamp)
            entries.append({'id':key,'uuid':uuid,'title':str(row.get('title') or '').strip() or row['content'].strip()[:60],
                'body':row['content'],'created_at':created,'updated_at':timestamp(row.get('updatedAt'),created),'original':row})
        links=data.get('links',[])
        if links:warnings.append(f'保留备份中的 {len(links)} 条旧关联信息；它们不会直接变成已审核的 Scene 关系。')
        return {'format':'operit','entries':entries,'warnings':warnings,'links':links,'export_date':data.get('exportDate'),'source_hash':source_hash}
    sillytavern_header=None
    if isinstance(data,list) and data and isinstance(data[0],dict) and 'mes' not in data[0] and (
            'chat_metadata' in data[0] or {'user_name','character_name'}<=data[0].keys()):
        sillytavern_header=data[0]
        metadata=sillytavern_header.get('chat_metadata',{})
        if not isinstance(metadata,dict):raise ValueError('SillyTavern chat_metadata 必须是对象')
        integrity=metadata.get('integrity');created=sillytavern_header.get('create_date')
        session_key=['integrity',integrity] if integrity else ['create_date',created,
            sillytavern_header.get('user_name'),sillytavern_header.get('character_name')] if created else None
        if session_key:
            session='sillytavern-'+digest(encode(session_key))[:32]
        else:
            session='sillytavern-file-'+digest(encode(data))[:32]
            warnings.append('SillyTavern 缺少 integrity / create_date，会话标识由完整导出生成；裁剪或追加后无法跨文件自动去重。')
        data=[{'id':session,'messages':data[1:],'sillytavern':True}]
    if isinstance(data,dict) and 'conversations' in data:data=data['conversations']
    if isinstance(data,dict) and ('role' in data or 'sender' in data):data=[data]
    if isinstance(data,list) and data and all(isinstance(row,dict) and ('role' in row or 'sender' in row) for row in data):
        # JSONL may carry multiple sessions; preserve their explicit separation.
        groups={}
        for row in data:groups.setdefault(first_id(row.get('session_id'),row.get('conversation_id')),[]).append(row)
        data=[{'messages':rows,'id':key} for key,rows in groups.items()]
    conversations=data if isinstance(data,list) else [data]
    entries=[];formats=set();skipped=0;missing_times=0
    for conversation in conversations:
        if not isinstance(conversation,dict):raise ValueError('对话条目必须是对象')
        if 'mapping' in conversation:messages=chatgpt_messages(conversation);fmt='chatgpt'
        elif 'chat_messages' in conversation:messages=conversation['chat_messages'];fmt='claude'
        elif conversation is aru:messages=conversation['messages'];fmt='aru'
        elif 'messages' in conversation:messages=conversation['messages'];fmt='sillytavern' if conversation.get('sillytavern') else 'text' if extension in ('.txt','.md') else 'messages'
        elif 'events' in conversation:messages=conversation['events'];fmt='raw'
        else:raise ValueError('无法识别聊天记录，请提供 Claude、ChatGPT、SillyTavern、messages/events 或带角色的文本导出')
        if not isinstance(messages,list):raise ValueError('messages 必须是列表')
        formats.add(fmt)
        default_session=first_id(conversation.get('uuid'),conversation.get('id'),conversation.get('conversation_id'),
                                 conversation.get('session_id'))
        positions={}
        native_ids={};hidden=0;position_ids=0;colliding_times=0
        for index,message in enumerate(messages):
            if not isinstance(message,dict):raise ValueError('消息必须是对象')
            session=default_session
            if fmt in ('messages','raw'):
                session=first_id(message.get('session_id'),message.get('conversation_id')) or default_session
            if session is None:
                default_session=session='file-'+digest(encode(messages))[:24]
            position=positions.get(session,0)
            positions[session]=position+1
            author=message.get('author',{});author=author if isinstance(author,dict) else {}
            if fmt=='sillytavern':
                if not isinstance(message.get('is_user'),bool) or not isinstance(message.get('mes'),str):
                    raise ValueError(f'SillyTavern 第 {index+1} 条消息需要布尔 is_user 和字符串 mes，未开始导入')
                # is_system also marks hidden dialogue; it is not a role.
                role='user' if message['is_user'] else 'assistant'
            else:role=str(message.get('sender') or message.get('role') or author.get('role') or '').lower()
            role={'human':'user','ai':'assistant','bot':'assistant'}.get(role,role)
            if role not in ('user','assistant'):skipped+=1;continue
            value=message['mes'] if fmt=='sillytavern' else message.get('text',message.get('content',''));text=text_content(value)
            if not text.strip():skipped+=1;continue
            original_time=message.get('send_date') if fmt=='sillytavern' else message.get('created_at',message.get('create_time',message.get('timestamp',message.get('time'))))
            if original_time in (None,''):missing_times+=1
            created=timestamp(original_time,stamp)
            message_id=first_id(message.get('uuid'),message.get('id'),message.get('source_event_id'),message.get('message_id'))
            if fmt=='sillytavern':
                hidden+=message.get('is_system') is True
                if not message_id and original_time not in (None,''):
                    key=encode([created,role]);ordinal=native_ids.get(key,0);native_ids[key]=ordinal+1
                    message_id='send-date:'+key+':'+str(ordinal)
                    colliding_times+=ordinal>0
                elif not message_id:position_ids+=1
            message_id=str(message_id or f'position-{position}')
            entries.append({'source':'import-'+fmt,'source_event_id':digest(encode([session,message_id])),
                'session_id':session,'conversation_id':session,'role':role,'text':text,
                'created_at':created,'metadata':{'original_message_id':message_id,
                    'original_timestamp':original_time,'timestamp_source':'export' if original_time not in (None,'') else 'import_time',
                    'original_message':message,'conversation_title':conversation.get('name',conversation.get('title','')),
                    'source_file':Path(filename).name}})
        if hidden:warnings.append(f'{hidden} 条 SillyTavern 隐藏消息按 is_user 保留为原话；is_system 不作为系统角色过滤。')
        if position_ids:warnings.append(f'{position_ids} 条 SillyTavern 消息缺少消息 ID 和 send_date，按会话内位置识别；不要裁剪或重排这些消息后期待跨文件去重。')
        if colliding_times:warnings.append('SillyTavern 同一角色有多条消息的 send_date 相同，按出现顺序区分；分段时请将这些同时间消息留在同一段，保留完整顺序。')
    if skipped:warnings.append(f'{skipped} 条系统、工具或无文字消息未作为对话导入；文字消息中的原始结构保留在元数据里。')
    if missing_times:warnings.append(f'{missing_times} 条消息没有时间，使用首次导入时间归档，并标注“原始时间未知”。')
    return {'format':'+'.join(sorted(formats)),'entries':entries,'warnings':warnings,'source_hash':source_hash,
            **({'sillytavern_header':sillytavern_header} if sillytavern_header is not None else {})}


def imported_text(text,cleaned=None):
    """Use the archive's client-context cleanup, preserving ordinary outer whitespace."""
    if not isinstance(text,str):return None
    if cleaned is None:cleaned=strip_raw_client_context(text)
    return text if cleaned==text.strip() else cleaned


class ImportArchive(RawEventStore):
    def _normalize_event(self,raw,*,default_source,ingested_at):
        event,error=super()._normalize_event(raw,default_source=default_source,ingested_at=ingested_at)
        if event:
            event['text']=imported_text(raw['text'],event['text'])
            event['event_hash']=self._event_hash(**{key:event[key] for key in
                ('source','source_event_id','role','text','created_at','conversation_id','session_id')})
        return event,error


def initialize_imports(database):
    with Store(database) as store:
        store.conn.executescript('''
            CREATE TABLE IF NOT EXISTS file_imports (id TEXT PRIMARY KEY,filename TEXT NOT NULL,format TEXT NOT NULL,
                payload_json TEXT NOT NULL,cursor INTEGER NOT NULL DEFAULT 0,inserted INTEGER NOT NULL DEFAULT 0,
                duplicate INTEGER NOT NULL DEFAULT 0,errors_json TEXT NOT NULL DEFAULT '[]',created_at TEXT NOT NULL,
                tagging INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS file_import_entries (
                upload_id TEXT NOT NULL REFERENCES file_imports(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,entry_json TEXT NOT NULL,
                PRIMARY KEY(upload_id,position));
            CREATE TABLE IF NOT EXISTS import_tag_jobs (document_id TEXT PRIMARY KEY,body_hash TEXT NOT NULL,upload_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS tagging_outbox (
                document_id TEXT PRIMARY KEY
            );
            CREATE TRIGGER IF NOT EXISTS tagging_revision_insert AFTER INSERT ON revisions BEGIN
                INSERT OR IGNORE INTO tagging_outbox(document_id)
                SELECT NEW.document_id WHERE EXISTS (
                    SELECT 1 FROM documents WHERE id=NEW.document_id AND kind IN ('event','scene'));
            END;
            CREATE TRIGGER IF NOT EXISTS tagging_binding_insert AFTER INSERT ON evidence_bindings BEGIN
                INSERT OR IGNORE INTO tagging_outbox(document_id)
                SELECT NEW.document_id WHERE EXISTS (
                    SELECT 1 FROM documents WHERE id=NEW.document_id AND kind IN ('event','scene'));
            END;
            CREATE TRIGGER IF NOT EXISTS tagging_binding_update AFTER UPDATE ON evidence_bindings BEGIN
                INSERT OR IGNORE INTO tagging_outbox(document_id)
                SELECT NEW.document_id WHERE EXISTS (
                    SELECT 1 FROM documents WHERE id=NEW.document_id AND kind IN ('event','scene'));
            END;
            CREATE TRIGGER IF NOT EXISTS tagging_binding_delete AFTER DELETE ON evidence_bindings BEGIN
                INSERT OR IGNORE INTO tagging_outbox(document_id)
                SELECT OLD.document_id WHERE EXISTS (
                    SELECT 1 FROM documents WHERE id=OLD.document_id AND kind IN ('event','scene'));
            END;
            CREATE TRIGGER IF NOT EXISTS tagging_document_lifecycle AFTER UPDATE OF lifecycle ON documents
            WHEN NEW.kind IN ('event','scene') BEGIN
                INSERT OR IGNORE INTO tagging_outbox(document_id) VALUES (NEW.id);
            END;
        ''')
        # Old uploads are split once, atomically, without changing their cursor,
        # errors, tagging choice or history boundary. New uploads start split.
        with store.transaction(immediate=True):
            columns={row[1] for row in store.conn.execute('PRAGMA table_info(file_imports)')}
            if 'total' not in columns:
                store.conn.execute('ALTER TABLE file_imports ADD COLUMN total INTEGER')
            for row in store.conn.execute('SELECT id FROM file_imports WHERE total IS NULL').fetchall():
                data=json.loads(store.conn.execute('SELECT payload_json FROM file_imports WHERE id=?',(row['id'],)).fetchone()[0])
                save_entries(store,row['id'],data)
            marker=store.conn.execute("SELECT 1 FROM background_state WHERE name='tagging_outbox_seeded_v1'").fetchone()
            if not marker:
                store.conn.execute("INSERT OR IGNORE INTO tagging_outbox(document_id) "
                    "SELECT id FROM documents WHERE kind IN ('event','scene') AND lifecycle='active'")
                store.conn.execute("INSERT INTO background_state(name,value_json) VALUES ('tagging_outbox_seeded_v1','{\"status\":\"done\"}')")
            archive_imported_originals(store.conn)


def import_summary(data):
    entries=data['entries']
    summary={key:value for key,value in data.items() if key!='entries'}
    summary.update(total=len(entries),sessions=len({item['session_id'] for item in entries}) if data['format']!='operit' else 0,
        preview=[{'role':item.get('role'),'title':item.get('title'),
                  'text':item.get('text',item.get('body',''))[:500]} for item in entries[:3]])
    return summary


def save_entries(store,identifier,data):
    """Keep the small report separate from the ordered, durable import input."""
    entries=data['entries']
    summary=import_summary(data)
    store.conn.executemany('INSERT INTO file_import_entries(upload_id,position,entry_json) VALUES (?,?,?)',
        ((identifier,index,encode(item)) for index,item in enumerate(entries)))
    store.conn.execute('UPDATE file_imports SET total=?,payload_json=? WHERE id=?',
                       (len(entries),encode(summary),identifier))


def archive_imported_originals(conn, upload_id=None):
    """Keep imported-history exclusion as a compact, reversible upload boundary."""
    conn.execute('CREATE TABLE IF NOT EXISTS raw_processing(raw_id INTEGER PRIMARY KEY,operation_id TEXT NOT NULL,outcome TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS pipeline_import_boundaries('
                 'upload_id TEXT PRIMARY KEY,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,'
                 'released INTEGER NOT NULL DEFAULT 0)')
    columns={row[1] for row in conn.execute('PRAGMA table_info(pipeline_import_boundaries)')}
    if 'released' not in columns:
        conn.execute('ALTER TABLE pipeline_import_boundaries ADD COLUMN released INTEGER NOT NULL DEFAULT 0')
    tables={row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'file_imports','raw_events'}<=tables:return
    # Migrate the old per-message markers before removing them. One upload boundary
    # replaces hundreds or thousands of archived_only rows and can later be released
    # without rewriting the raw archive.
    conn.execute("CREATE INDEX IF NOT EXISTS raw_processing_archived_only ON raw_processing(operation_id COLLATE NOCASE) WHERE outcome='archived_only'")
    if conn.execute("SELECT 1 FROM raw_processing WHERE outcome='archived_only' AND operation_id LIKE 'file-import:%' LIMIT 1").fetchone():
        conn.execute("""INSERT OR IGNORE INTO pipeline_import_boundaries(upload_id)
            SELECT DISTINCT substr(operation_id,13) FROM raw_processing
            WHERE outcome='archived_only' AND operation_id LIKE 'file-import:%'""")
        conn.execute("""DELETE FROM raw_processing
            WHERE outcome='archived_only' AND operation_id LIKE 'file-import:%'""")
    if upload_id:
        conn.execute("""INSERT OR IGNORE INTO pipeline_import_boundaries(upload_id,released)
            SELECT ?,0 WHERE EXISTS (
                SELECT 1 FROM raw_events WHERE json_extract(metadata_json,'$.import_upload_id')=?)""",
            (str(upload_id),str(upload_id)))


def release_imported_originals(database, upload_id, *, skip=False):
    """Choose whether a completed conversation import enters Event processing."""
    identifier=str(upload_id or '').strip()
    if not identifier:
        raise ValueError('导入任务 ID 不能为空')
    initialize_imports(database)
    with Store(database) as store,store.transaction(immediate=True):
        row=store.conn.execute('SELECT id,format,cursor,total FROM file_imports WHERE id=?',(identifier,)).fetchone()
        if row is None:
            raise ValueError('找不到导入任务')
        if row['format']=='operit':
            raise ValueError('Operit 记忆导入不属于原话 Event 整理')
        if int(row['cursor'])!=int(row['total']):
            raise ValueError('请先完成这份聊天记录的导入')
        originals=store.conn.execute("SELECT count(*) FROM raw_events WHERE json_extract(metadata_json,'$.import_upload_id')=?",(identifier,)).fetchone()[0]
        if skip:
            boundary=store.conn.execute('SELECT released FROM pipeline_import_boundaries WHERE upload_id=?',(identifier,)).fetchone()
            if originals and (boundary is None or boundary['released']):
                raise ValueError('这份原话已加入整理，不能再跳过；请在摘要配置中查看任务。')
            store.conn.execute("INSERT INTO background_state(name,value_json) VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value_json=excluded.value_json",
                               ('import-choice:'+identifier,json.dumps({'choice':'skip'})))
            return {'status':'skipped','upload_id':identifier,'originals':int(originals or 0)}
        store.conn.execute('DELETE FROM background_state WHERE name=?',('import-choice:'+identifier,))
        released=store.conn.execute('UPDATE pipeline_import_boundaries SET released=1 WHERE upload_id=? AND released=0',(identifier,)).rowcount
    return {'status':'released' if released else 'unchanged','upload_id':identifier,
            'originals':int(originals or 0),'released':bool(released)}


def report(row):
    data=json.loads(row['payload_json']);total=row['total'];cursor=row['cursor'];errors=json.loads(row['errors_json'])
    return {'id':row['id'],'filename':row['filename'],'format':row['format'],'total':total,'processed':cursor,
        'inserted':row['inserted'],'duplicate':row['duplicate'],'failed':len(errors),'errors':errors[:20],
        'status':'completed' if cursor==total else 'ready' if not cursor else 'paused',
        'warnings':data['warnings'],'tagging':bool(row['tagging']),
        'sessions':data['sessions'],'preview':data['preview']}


def stage(database,content,filename,mode,tagging,*,inspect_only=False):
    if not inspect_only:initialize_imports(database)
    key='upload:'+digest(content)
    # The cancellable inspection process must not stage data or migrate an old database.
    with Store(database,read_only=True) as store:
        row=None
        if not inspect_only or any(c[1]=='total' for c in store.conn.execute('PRAGMA table_info(file_imports)')):
            row=store.conn.execute('SELECT * FROM file_imports WHERE id=? AND total IS NOT NULL',(key,)).fetchone()
    if row:
        if (mode=='operit' and row['format']!='operit') or (mode=='conversation' and row['format']=='operit'):
            raise ValueError('已识别的文件格式与所选类型不同')
        return report(row)
    data=parse_file(content,filename,identity(database),mode)
    if not data['entries']:raise ValueError('文件中没有可导入的文字条目')
    if inspect_only:
        summary=import_summary(data)
        return {**report({'id':key,'filename':Path(filename).name,'format':data['format'],'total':summary['total'],
            'payload_json':encode(summary),'cursor':0,'errors_json':'[]','inserted':0,'duplicate':0,
            'tagging':tagging and data['format']=='operit'}),'unstaged':True}
    with Store(database) as store,store.transaction(immediate=True):
        inserted=store.conn.execute('INSERT OR IGNORE INTO file_imports (id,filename,format,payload_json,created_at,tagging) VALUES (?,?,?,?,?,?)',
            (key,Path(filename).name,data['format'],'{}',now(),int(tagging and data['format']=='operit'))).rowcount
        if inserted:save_entries(store,key,data)
        return report(store.conn.execute('SELECT * FROM file_imports WHERE id=?',(key,)).fetchone())


def import_scene(store,item,upload,data):
    old=store.read(item['id'])
    if old:
        if old['body_md']!=item['body']:raise Conflict('同一 Operit UUID 的正文不同，未覆盖现有记忆')
        marker='import-archive:'+item['id']
        archived=store.conn.execute('SELECT value_json FROM background_state WHERE name=?',(marker,)).fetchone()
        if old['lifecycle']!='archived' or not archived or json.loads(archived[0])!=old['updated_at']:
            return 'duplicate'
        store.set_lifecycle(item['id'],'active')
        store.conn.execute('DELETE FROM background_state WHERE name=?',(marker,))
        meta={**old['metadata'],'import_source_hash':data['source_hash'],'import_source_file':upload['filename'],
              'import_owned_revision':old['revision']+1}
        store.revise(item['id'],expected_revision=old['revision'],title=old['title'],body_md=old['body_md'],metadata=meta)
        store.conn.execute('INSERT INTO index_outbox(document_id) VALUES (?)',(item['id'],))
        if upload['tagging']:
            store.conn.execute('INSERT OR IGNORE INTO import_tag_jobs(document_id,body_hash,upload_id) VALUES (?,?,?)',
                               (item['id'],digest(item['body']),upload['id']))
        return 'inserted'
    meta={'object_kind':'scene','memory_value_source':'imported_original','import_format':'operit','operit_uuid':item['uuid'],
        'operit_original':item['original'],'import_source_hash':data['source_hash'],'import_source_file':upload['filename'],
        'operit_export_date':data.get('export_date'),'canonical_domain':'general','domain':['general'],
        'scene_cues':[],
        'date':datetime.fromisoformat(item['created_at']).astimezone(timezone(timedelta(hours=8))).date().isoformat(),
        'scene_status':'active','active':True}
    store.create(item['id'],'scene',item['title'],item['body'],metadata=meta,
        created_at=item['created_at'],updated_at=item['updated_at'])
    source=store.add_source(encode(['operit_memory',item['uuid'] or item['id']]),item['body'],
        metadata={'type':'operit_memory','item_id':item['uuid'],'source_file':upload['filename'],
                  'source_system':'operit','message_id':item['uuid'] or item['id'],'session_id':'',
                  'created_at':item['created_at'],'original':item['original']})
    store.bind(item['id'],source,actor='import')
    store.conn.execute('INSERT INTO index_outbox(document_id) VALUES (?)',(item['id'],))
    if upload['tagging']:store.conn.execute('INSERT OR IGNORE INTO import_tag_jobs(document_id,body_hash,upload_id) VALUES (?,?,?)',
        (item['id'],digest(item['body']),upload['id']))
    return 'inserted'


def import_originals(store,archive,batch,identifier,start,errors,counts):
    normalized=[];stamp=now()
    for offset,item in enumerate(batch):
        try:
            item={**item,'metadata':{**item['metadata'],'import_upload_id':identifier}}
            event,error=archive._normalize_event(item,default_source=item['source'],ingested_at=stamp)
            if event is None:raise ValueError('原话不符合归档要求：'+error)
            normalized.append((offset,event))
        except (ValueError,KeyError) as exc:
            errors.append({'entry':start+offset+1,'message':str(exc)[:250]})
    # One indexed query per source, rather than a connection/query per message.
    sources={}
    for _,event in normalized:sources.setdefault(event['source'],[]).append(event['source_event_id'])
    existing={}
    for source,keys in sources.items():
        placeholders=','.join('?' for _ in keys)
        for old in store.conn.execute('SELECT source,source_event_id,text,role FROM raw_events '
                f"WHERE source=? AND source_event_id != '' AND source_event_id IN ({placeholders})",(source,*keys)):
            existing[(old['source'],old['source_event_id'])]=old
    for offset,event in normalized:
        key=(event['source'],event['source_event_id']);old=existing.get(key)
        if old and (old['text']!=event['text'] or old['role']!=event['role']):
            errors.append({'entry':start+offset+1,'message':'同一原始消息 ID 的内容不同，未覆盖已存原话'})
            continue
        if old:status='duplicate'
        else:
            status,_=archive._insert_event_on_connection(store.conn,event)
            if status=='inserted':existing[key]=event
        counts[status]+=1


def advance_import(settings,identifier,*,batch_size=DEFAULT_BATCH_SIZE):
    if type(batch_size) is not int or not 1<=batch_size<=LARGE_BATCH_SIZE:
        raise ValueError(f'batch_size must be 1..{LARGE_BATCH_SIZE}')
    initialize_imports(settings.database)
    # Schema setup is outside the write transaction; row inserts below reuse it.
    archive=ImportArchive({'raw_events':{'db_path':str(settings.database)}})
    with Store(settings.database) as store,store.transaction(immediate=True):
        from .work_tasks import ACTIVE, _get
        active=ACTIVE.get()
        if active and active[1]=='import:'+identifier:
            task=_get(store,active[1])
            if task.get('run_id')!=active[2] or task['status']!='running':
                raise ValueError('这次导入任务已结束')
        row=store.conn.execute('SELECT * FROM file_imports WHERE id=?',(identifier,)).fetchone()
        if row is None:raise ValueError('找不到导入任务')
        data=json.loads(row['payload_json']);start=row['cursor'];errors=json.loads(row['errors_json'])
        counts={'inserted':0,'duplicate':0};batch=[];chars=0
        for entry in store.conn.execute('SELECT position,entry_json FROM file_import_entries '
                'WHERE upload_id=? AND position>=? ORDER BY position LIMIT ?', (identifier,start,batch_size)):
            if entry['position']!=start+len(batch):raise ValueError('导入条目缺失，未推进进度')
            size=len(entry['entry_json'])
            if batch and chars+size>MAX_BATCH_CHARS:break
            batch.append(json.loads(entry['entry_json']));chars+=size
        if start<row['total'] and not batch:raise ValueError('导入条目缺失，未推进进度')
        if row['format']!='operit':
            import_originals(store,archive,batch,identifier,start,errors,counts)
            if counts['inserted']:
                store.conn.execute('INSERT OR IGNORE INTO pipeline_import_boundaries(upload_id) VALUES (?)',(identifier,))
        else:
            for offset,item in enumerate(batch):
                try:
                    with store.transaction():
                        status=import_scene(store,item,row,data)
                        store.conn.execute("""UPDATE file_import_entries SET entry_json=json_set(entry_json,'$.scene_inserted',?)
                            WHERE upload_id=? AND position=?""",(int(status=='inserted'),identifier,start+offset))
                    counts[status]+=1
                except (ValueError,KeyError) as exc:
                    errors.append({'entry':start+offset+1,'message':str(exc)[:250]})
            from .compat.scenes import map_evidence_ids
            map_evidence_ids(store,[item['id'] for item in batch if 'id' in item])
            from .recall.passage_layouts import prepare_layouts
            prepare_layouts(settings,[item['id'] for item in batch if 'id' in item],store=store)
        store.conn.execute('UPDATE file_imports SET cursor=?,inserted=inserted+?,duplicate=duplicate+?,errors_json=? WHERE id=?',
            (start+len(batch),counts['inserted'],counts['duplicate'],encode(errors),identifier))
        return {**report(store.conn.execute('SELECT * FROM file_imports WHERE id=?',(identifier,)).fetchone()),
                'batch_processed':len(batch)}


def list_imports(database,selected=None):
    initialize_imports(database)
    with Store(database,read_only=True) as store:
        items=[report(row) for row in store.conn.execute('SELECT * FROM file_imports ORDER BY created_at DESC,rowid DESC LIMIT 10')]
        if selected and all(item['id']!=selected for item in items):
            row=store.conn.execute('SELECT * FROM file_imports WHERE id=?',(selected,)).fetchone()
            if row:items.append(report(row))
        return items


def undo_originals(store,upload,apply):
    from .work_tasks import _get, _recover
    from .extensions.pipeline import UNFINISHED
    conn=store.conn
    tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'raw_events' not in tables:return [],0
    identifier=upload['id']
    owned="json_extract(metadata_json,'$.import_upload_id')=?"
    conn.execute('CREATE TEMP TABLE undo_raw(id INTEGER PRIMARY KEY)')
    conn.execute(f'INSERT INTO undo_raw SELECT id FROM raw_events WHERE {owned}',(identifier,))
    total=conn.execute('SELECT count(*) FROM undo_raw').fetchone()[0]
    if not total:return [],0
    # Keep originals already claimed by another processed file or used as evidence.
    conn.execute('CREATE TEMP TABLE shared_raw(id INTEGER PRIMARY KEY,upload_id TEXT NOT NULL)')
    conn.execute("""INSERT OR IGNORE INTO shared_raw
        SELECT r.id,f.id FROM file_imports f JOIN file_import_entries e ON e.upload_id=f.id AND e.position<f.cursor
        JOIN raw_events r ON r.source=json_extract(e.entry_json,'$.source') AND r.source_event_id!=''
          AND r.source_event_id=json_extract(e.entry_json,'$.source_event_id')
        JOIN undo_raw u ON u.id=r.id
        WHERE f.id!=? AND f.duplicate>0 AND NOT EXISTS (
            SELECT 1 FROM json_each(f.errors_json) error WHERE json_extract(error.value,'$.entry')=e.position+1)
        ORDER BY f.created_at,f.id""",(identifier,))
    # Removing or changing ownership must not strand a file-scoped Agent
    # handoff or silently enlarge a queued summary for another upload.
    files={identifier,*(r[0] for r in conn.execute('SELECT DISTINCT upload_id FROM shared_raw'))}
    task=_recover(_get(store,'pipeline'))
    queued=[*task.get('file_queue',[]),task.get('followup_arguments') or {}]
    if task['status'] in ('queued','running'):queued.append(task.get('arguments') or {})
    if any(entry.get('upload_id') in files for entry in queued):
        raise ValueError('相关文件正在排队或整理，请先暂停整理或等待任务完成。')
    if 'pipeline_batches' in tables and conn.execute(f"""SELECT 1 FROM pipeline_batches
            WHERE status IN ({UNFINISHED},'waiting_materials')
            AND json_extract(input_json,'$.summary_upload_id') IN (SELECT value FROM json_each(?)) LIMIT 1""",
            (encode(sorted(files)),)).fetchone():
        raise ValueError('相关文件还有未完成的单文件摘要，请先完成 Agent 任务或处理待办。')
    if 'pipeline_pending_materials' in tables:
        # A pending item's recovery compares the entire frozen metadata, including
        # the upload owner. Even relinking a duplicate would break that check.
        if conn.execute("""SELECT 1 FROM pipeline_pending_materials p,json_each(p.source_ids_json) m
                WHERE p.status IN ('open','running') AND m.value IN undo_raw LIMIT 1""").fetchone():
            raise ValueError('这份文件的原话仍在待办中，请先处理相关待办。')
        conn.execute("""DELETE FROM undo_raw WHERE id IN (
            SELECT m.value FROM pipeline_pending_materials p,json_each(p.source_ids_json) m)""")
    conn.execute('DELETE FROM undo_raw WHERE id IN (SELECT id FROM shared_raw)')
    # An upload tag by itself is not proof that this file wrote the row.
    # Only the processed prefix, with matching identity and original text,
    # can be removed. A changed or unrecognized original stays searchable.
    conn.create_function('imported_text',1,imported_text)
    conn.execute("""DELETE FROM undo_raw WHERE id NOT IN (
        SELECT r.id FROM file_import_entries e JOIN raw_events r
          ON r.source=json_extract(e.entry_json,'$.source') AND r.source_event_id!=''
         AND r.source_event_id=json_extract(e.entry_json,'$.source_event_id')
        WHERE e.upload_id=? AND e.position<? AND r.role=json_extract(e.entry_json,'$.role')
          AND r.text=imported_text(json_extract(e.entry_json,'$.text')))""",(identifier,upload['cursor']))
    conn.execute("""DELETE FROM undo_raw WHERE id IN (
        SELECT r.id FROM undo_raw u JOIN raw_events r ON r.id=u.id
        JOIN sources s ON s.source_key=json_array(r.source,r.session_id,r.source_event_id))""")
    for table in ('raw_processing','pipeline_routes','pipeline_route_provenance'):
        if table in tables:conn.execute(f'DELETE FROM undo_raw WHERE id IN (SELECT raw_id FROM {table})')
    if 'fact_event_sources' in tables:
        conn.execute("""DELETE FROM undo_raw WHERE id IN (SELECT r.id FROM fact_event_sources s JOIN raw_events r
            ON r.source=s.source_system AND r.session_id=s.session_id AND r.source_event_id=s.message_id AND r.source_event_id!='')""")
    if 'pipeline_batches' in tables:
        for field in ('messages','routing_messages','parked','recent'):
            conn.execute("""DELETE FROM undo_raw WHERE id IN (SELECT json_extract(m.value,'$.id')
                FROM pipeline_batches b,json_each(b.input_json,?) m)""",('$.'+field,))
    ids=[r[0] for r in conn.execute('SELECT id FROM undo_raw ORDER BY id')]
    if apply:
        if 'raw_events_fts' in tables:
            conn.execute("""INSERT INTO raw_events_fts(raw_events_fts,rowid,text,source,conversation_id,session_id)
                SELECT 'delete',id,text,source,conversation_id,session_id FROM raw_events
                WHERE id IN undo_raw AND id IN (SELECT id FROM raw_events_fts_docsize)""")
        conn.execute('DELETE FROM raw_events WHERE id IN undo_raw')
        conn.execute("""INSERT OR IGNORE INTO pipeline_import_boundaries(upload_id,released)
            SELECT DISTINCT upload_id,COALESCE((SELECT released FROM pipeline_import_boundaries WHERE upload_id=?),0)
            FROM shared_raw""",(identifier,))
        # Detaching a retained row, or moving it under an already released
        # duplicate, must not turn an archive-only choice into paid work.
        conn.execute(f"""INSERT INTO raw_processing SELECT id,'import-undo','archived_only'
            FROM raw_events WHERE {owned} AND EXISTS
            (SELECT 1 FROM pipeline_import_boundaries WHERE upload_id=? AND released=0)
            AND NOT EXISTS (SELECT 1 FROM shared_raw s JOIN pipeline_import_boundaries b
                ON b.upload_id=s.upload_id WHERE s.id=raw_events.id AND b.released=0)
            ON CONFLICT(raw_id) DO UPDATE SET operation_id=excluded.operation_id,outcome=excluded.outcome
            WHERE raw_processing.outcome='auto_boundary'""",(identifier,identifier))
        conn.execute("""UPDATE raw_events AS r SET metadata_json=json_set(metadata_json,'$.import_upload_id',
            (SELECT upload_id FROM shared_raw WHERE id=r.id)) WHERE r.id IN (SELECT id FROM shared_raw)""")
        for owner,n in conn.execute('SELECT upload_id,count(*) FROM shared_raw GROUP BY upload_id'):
            conn.execute('UPDATE file_imports SET inserted=inserted+?,duplicate=duplicate-? WHERE id=?',(n,n,owner))
        conn.execute(f"UPDATE raw_events SET metadata_json=json_remove(metadata_json,'$.import_upload_id') WHERE {owned}",(identifier,))
    return ids,total-len(ids)


def unchanged_import_scene(store,row):
    from .tagging_entities import TAGGING_FIELDS
    metadata=json.loads(row['metadata_json'])
    original=metadata.get('import_owned_revision',1)
    if row['revision']==original:return True
    if row['revision']!=original+1 or metadata.get('operit_tagging_status')!='done':return False
    before=store.read(row['id'],revision=original)
    if before['metadata'].get('operit_tagging_status')=='done':return False
    generated={*TAGGING_FIELDS,'scene_cues','operit_cues_generated'}
    return (before['title']==row['title'] and before['body_sha256']==row['body_sha256']
            and {k:v for k,v in metadata.items() if k not in generated}==
                {k:v for k,v in before['metadata'].items() if k not in generated})


def undo_scenes(store,upload,apply):
    conn=store.conn
    if not upload['inserted']:return [],0
    owned=conn.execute("""SELECT DISTINCT d.id,d.revision,d.lifecycle,d.manual_surface,r.metadata_json,r.title,r.body_sha256
        FROM file_import_entries e JOIN documents d ON d.id=json_extract(e.entry_json,'$.id')
        JOIN revisions r ON r.document_id=d.id AND r.number=d.revision
        WHERE e.upload_id=? AND e.position<? AND d.kind='scene' AND
        COALESCE(json_extract(e.entry_json,'$.scene_inserted'),
            json_extract(r.metadata_json,'$.import_source_hash')=?)=1""",
        (upload['id'],upload['cursor'],upload['id'].removeprefix('upload:'))).fetchall()
    copies={}
    for row in conn.execute("""SELECT json_extract(e.entry_json,'$.id'),f.id,e.position FROM file_import_entries e
        JOIN file_imports f ON f.id=e.upload_id WHERE f.format='operit' AND f.duplicate>0 AND f.id!=?
        AND e.position<f.cursor AND COALESCE(json_extract(e.entry_json,'$.scene_inserted'),0)=0
        AND NOT EXISTS (SELECT 1 FROM json_each(f.errors_json) error WHERE json_extract(error.value,'$.entry')=e.position+1)
        ORDER BY f.created_at,f.id,e.position""",(upload['id'],)):
        copies.setdefault(row[0],(row[1],row[2]))
    shared={r[0] for r in conn.execute("SELECT target_id FROM narrative_materials WHERE kind='scene'")}
    shared.update(r[0] for r in conn.execute("""SELECT scene.value FROM documents d
        JOIN revisions r ON r.document_id=d.id AND r.number=d.revision,
        json_each(r.metadata_json,'$.legacy_registry.linked_scene_ids') scene WHERE d.kind='narrative'"""))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_events'").fetchone():
        shared.update(r[0] for r in conn.execute("SELECT DISTINCT covered_by_scene_id FROM fact_events WHERE covered_by_scene_id!=''"))
    shared.update(r[0] for r in conn.execute("""SELECT document_id FROM personal_records WHERE deleted=0
        AND (scope!='favorite' OR json_extract(payload_json,'$.favorite')=1)"""))
    shared.update(r[0] for r in conn.execute("""SELECT m.value FROM background_state s,
        json_each(s.value_json,'$.resume.selected_ids') m WHERE s.name='deployment_settings'"""))
    for table in ('scene_relations','scene_proposals'):
        for column in ('source_scene_id','target_scene_id'):
            shared.update(r[0] for r in conn.execute(f'SELECT {column} FROM {table}'))
    shared.update(r[0] for r in conn.execute("""SELECT DISTINCT b.document_id FROM evidence_bindings b
        JOIN evidence_actions a ON a.binding_id=b.id WHERE a.actor!='import'"""))
    archived=[]
    kept=0
    for row in owned:
        key=row['id']
        if key in copies:
            if apply:
                owner,position=copies[key]
                conn.execute("""UPDATE file_import_entries SET entry_json=json_set(entry_json,'$.scene_inserted',1)
                    WHERE upload_id=? AND position=?""",(owner,position))
                conn.execute('UPDATE file_imports SET inserted=inserted+1,duplicate=duplicate-1 WHERE id=?',(owner,))
                conn.execute("""UPDATE import_tag_jobs SET upload_id=? WHERE document_id=? AND upload_id=?
                    AND EXISTS (SELECT 1 FROM file_imports WHERE id=? AND tagging=1)""",
                    (owner,key,upload['id'],owner))
            kept+=1
            continue
        if row['lifecycle']!='active' or row['manual_surface']!=1 or key in shared or not unchanged_import_scene(store,row):
            kept+=1
            continue
        archived.append(key)
        if apply:
            store.set_lifecycle(key,'archived')
            stamp=conn.execute('SELECT updated_at FROM documents WHERE id=?',(key,)).fetchone()[0]
            conn.execute('INSERT OR REPLACE INTO background_state VALUES (?,?)',('import-archive:'+key,encode(stamp)))
            conn.execute('INSERT INTO index_outbox(document_id) VALUES (?)',(key,))
            conn.execute('DELETE FROM import_tag_jobs WHERE document_id=?',(key,))
    return sorted(archived),kept


def undo_import(database,identifier,*,expected=None):
    from .work_tasks import _get, _recover
    apply=expected is not None
    initialize_imports(database)
    with Store(database) as store,store.transaction(immediate=apply):
        conn=store.conn
        upload=conn.execute('SELECT * FROM file_imports WHERE id=?',(identifier,)).fetchone()
        if not upload:raise ValueError('找不到导入任务')
        if _recover(_get(store,'import:'+identifier))['status'] in ('running','queued'):
            raise ValueError('请先暂停导入，等当前批次保存后再撤销。')
        scenes=upload['format']=='operit'
        if scenes:
            ids,kept=undo_scenes(store,upload,apply)
        else:
            ids,kept=undo_originals(store,upload,apply)
        result={'id':identifier,'filename':upload['filename'],'created_at':upload['created_at'],
                'originals':0 if scenes else len(ids),'archived_scenes':len(ids) if scenes else 0,
                'original_ids':[] if scenes else ids,'scene_ids':ids if scenes else [],
                'kept':kept,'duplicate':upload['duplicate'],'remaining':upload['total']-upload['cursor']}
        if apply:
            if expected!=result:raise ValueError('这份导入已有变化，请重新查看撤销范围。')
            conn.execute('DELETE FROM file_imports WHERE id=?',(identifier,))
            conn.execute('DELETE FROM pipeline_import_boundaries WHERE upload_id=?',(identifier,))
            if scenes:conn.execute('DELETE FROM import_tag_jobs WHERE upload_id=?',(identifier,))
            conn.execute('DELETE FROM background_state WHERE name IN (?,?,?)',
                         ('work:import:'+identifier,'import-choice:'+identifier,'summary:'+identifier))
        return result
