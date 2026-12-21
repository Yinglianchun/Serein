import {ArrowClockwise,CircleNotch,FileArrowUp} from '@phosphor-icons/react';
import {useEffect,useRef,useState} from 'react';
import {importProgressSummary,pipelineReceipt,requestImport as request,summarizeFile} from '../utils/importProgress.js';

function readFile(file,signal) {
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();
    const abort=()=>reader.abort();
    signal.addEventListener('abort',abort,{once:true});
    reader.onload=()=>resolve(reader.result);
    reader.onerror=()=>reject(reader.error);
    reader.onabort=()=>reject(new DOMException('已取消','AbortError'));
    reader.onloadend=()=>signal.removeEventListener('abort',abort);
    reader.readAsText(file);
  });
}

export function ConversationImport({active=true}) {
  const [mode,setMode]=useState('auto'),[tagging,setTagging]=useState(true),[job,setJob]=useState(null);
  const [history,setHistory]=useState([]),[tags,setTags]=useState({}),[status,setStatus]=useState(''),[busy,setBusy]=useState(false);
  const recognition=useRef(null),draft=useRef(null),historyVersion=useRef(0);
  const selectedId=useRef(null);
  const [recognizing,setRecognizing]=useState(false),[undo,setUndo]=useState(null);
  const [removing,setRemoving]=useState(false);
  const keepButton=useRef(null);
  useEffect(()=>{if(undo)keepButton.current?.focus();},[undo]);
  const [dragging,setDragging]=useState(false);
  const [largeBatch,setLargeBatch]=useState(false);
  const running=['queued','running'].includes(job?.task?.status);
  const mounted=useRef(true),polling=useRef(false),statusRef=useRef(null);
  const [tagErrors,setTagErrors]=useState([]);
  useEffect(()=>{setLargeBatch(job?.task?.arguments?.large_batch===true);},[job?.id]);
  async function refresh() {
    const version=++historyVersion.current;
    const selected=selectedId.current;
    const result=await request(selected?'?selected='+encodeURIComponent(selected):'');
    if(!mounted.current||version!==historyVersion.current||selected!==selectedId.current)return;
    setHistory(result.items);setTags(result.tagging);setTagErrors(result.tagging_errors||[]);
    setJob(current=>current?.unstaged?current:result.items.find(item=>item.id===current?.id)||
      result.items.find(item=>['queued','running'].includes(item.task?.status))||result.items[0]||null);
    setUndo(scope=>{
      const current=result.items.find(item=>item.id===scope?.id);
      if(!current)return null;
      return ['queued','running'].includes(current.task?.status)?null:scope;
    });
  }
  useEffect(()=>{
    mounted.current=true;
    return()=>{mounted.current=false;recognition.current?.abort();};
  },[]);
  useEffect(()=>{
    if(!active)return;
    const poll=async()=>{if(document.hidden||polling.current)return;polling.current=true;
      try{await refresh();}catch(error){if(mounted.current)setStatus(error.message);}finally{polling.current=false;}};
    poll();const timer=setInterval(poll,2000);
    const visible=()=>{if(!document.hidden)poll();};
    document.addEventListener('visibilitychange',visible);
    return()=>{clearInterval(timer);document.removeEventListener('visibilitychange',visible);};
  },[active]);
  async function preview(file) {
    if(!file || busy || recognition.current)return;
    if(/\.db$/i.test(file.name)){
      setStatus(<>.db 数据库文件不能从聊天导入，文件未上传。恢复 Serein 实例请先停服并保留现有数据副本，详见<a className="settings-link" href="https://github.com/Yinglianchun/Serein/blob/main/docs/deployment-guide.md#8-数据在哪里与如何备份" target="_blank" rel="noreferrer">部署文档</a>。</>);
      window.requestAnimationFrame(()=>statusRef.current?.scrollIntoView?.({block:'nearest'}));
      return;
    }
    if(file.size>32_000_000){setStatus('文件超过 32 MB，请按会话拆分后导入。');return;}
    const controller=new AbortController();
    recognition.current=controller;
    setBusy(true);setRecognizing(true);setUndo(null);setStatus('正在识别文件…');
    try {
      const body={filename:file.name,content:await readFile(file,controller.signal),mode,tagging};
      if(controller.signal.aborted)return;
      const result=await request('/inspect',body,controller.signal);
      if(!mounted.current||controller.signal.aborted)return;
      draft.current=result.unstaged?body:null;
      selectedId.current=result.unstaged?null:result.id;
      setJob(result);setStatus(result.status==='completed'?'这份文件已处理过，请查看下方导入结果。':'已识别文件。核对预览后点“导入”。');
      if(!result.unstaged)await refresh();
    }catch(error){if(mounted.current&&!controller.signal.aborted)setStatus(error.message);}
    finally{if(mounted.current&&recognition.current===controller){recognition.current=null;setRecognizing(false);setBusy(false);}}
  }
  function cancelRecognition() {
    recognition.current?.abort();recognition.current=null;
    setRecognizing(false);setBusy(false);setStatus('已取消本次文件识别。');
  }
  async function run() {
    if(!job || busy || running || undo)return;
    setBusy(true);setStatus('正在提交后台导入任务…');
    try {
      if(job.unstaged){
        const staged=await request('/preview',{...draft.current,tagging});
        if(!mounted.current)return;
        if(staged.id!==job.id)throw new Error('文件已变化，请重新选择。');
        draft.current=null;selectedId.current=staged.id;setJob(staged);
        if(staged.status==='completed'){setStatus('这份文件已处理过。');await refresh();return;}
      }
      const task=await request('/'+encodeURIComponent(job.id)+'/continue',{large_batch:largeBatch});
      if(mounted.current){setJob(current=>({...current,task}));setStatus('已提交导入任务，可在上方查看进度。');await refresh();}
    }catch(error){if(mounted.current)setStatus(error.message);}
    finally{if(mounted.current)setBusy(false);}
  }
  async function pause() {
    if(busy)return;
    setBusy(true);
    try{
      const task=await request('/'+encodeURIComponent(job.id)+'/pause',{});
      setStatus(task.status==='paused'?'已暂停，可以继续或撤销这次导入。':'当前批次保存后会暂停，届时可以撤销这次导入。');
      await refresh();
    }catch(error){setStatus(error.message);}finally{setBusy(false);}
  }
  async function undoImport(confirm=false) {
    if(!job||job.unstaged||busy||running||(confirm&&undo?.id!==job.id))return;
    const path='/'+encodeURIComponent(job.id);
    setBusy(true);setRemoving(confirm);setStatus(confirm?'正在撤销…':'正在核对撤销范围…');
    try{
      if(!confirm){
        const scope=await request(path+'/undo-preview',{});
        if(mounted.current){setUndo(scope);setStatus('');}
        return;
      }
      const result=await request(path+'/undo',{confirm:job.id,preview:undo});
      if(!mounted.current)return;
      ++historyVersion.current;
      selectedId.current=null;
      setUndo(null);setJob(null);setHistory(items=>items.filter(item=>item.id!==job.id));
      const message='已撤销「'+result.filename+'」，可以重新选择文件。';
      setStatus(message);
      try{await refresh();}catch{setStatus(message+' 导入记录暂未刷新。');}
    }catch(error){
      setUndo(null);setStatus(error.message);
      if(confirm)await refresh().catch(()=>{});
    }finally{setRemoving(false);setBusy(false);}
  }
  async function includeInEvents(skip=false) {
    if(!job || busy || undo || job.format==='operit' || (skip&&!job.event_boundary_active))return;
    setBusy(true);setStatus(skip?'正在保存处理边界…':'正在提交后台摘要任务…');
    try{
      const receipt=skip?await request('/'+encodeURIComponent(job.id)+'/skip-summary',{}):await summarizeFile(job.id);
      const message=skip?'已跳过这份文件，原话仍保留。'
        :receipt.originals===0?'这份文件没有可加入的原话，未提交整理任务。'
        :(receipt.released?'这份文件已加入整理池。':'这份文件已在整理池中。')+pipelineReceipt(receipt.task);
      setStatus(message);
      try{await refresh();}
      catch(error){setStatus(message+' 导入记录刷新失败：'+error.message);}
    }catch(error){setStatus(error.message);}finally{setBusy(false);}
  }
  async function retryTagging(limit) {
    if(busy)return;
    setBusy(true);
    try{const result=await request('/retry-tagging',limit?{limit}:{});await refresh();setStatus(`已重新加入 ${result.queued} 条打标任务，每条只尝试一次。`);}
    catch(error){setStatus(error.message);}finally{setBusy(false);}
  }
  return <div className="conversation-import">
    <div className="settings-group__heading"><h4>对话与记忆导入</h4>
      <p>选文件后先识别，点“导入”才会保存。聊天记录可在导入后单独整理，Operit 记忆会逐条保存为 Scene。</p></div>
    <label className="settings-field"><span>文件类型</span><select disabled={busy||job?.unstaged} value={mode} onChange={event=>setMode(event.target.value)}>
      <option value="auto">自动识别</option><option value="conversation">聊天记录</option><option value="operit">Operit 记忆库</option></select></label>
    <label className="settings-toggle"><span><strong>Operit 记忆备份导入后自动打标</strong>
      <small>仅为 Operit 记忆补充主域、实体和召回线索，不处理聊天原话。保留正文和已有线索，未配置打标模型时等待。</small></span>
      <input type="checkbox" role="switch" checked={tagging} disabled={busy} onChange={event=>setTagging(event.target.checked)}/></label>
    <label className={'import-upload'+(dragging?' is-dragging':'')}
      onDragOver={event=>{event.preventDefault();if(!busy)setDragging(true);}}
      onDragLeave={()=>setDragging(false)}
      onDrop={event=>{event.preventDefault();setDragging(false);preview(event.dataTransfer.files[0]);}}>
      <FileArrowUp size={32} weight="light" aria-hidden="true"/>
      <strong>{recognizing?'正在识别文件…':'点击或拖入文件'}</strong>
      <span id="conversation-upload-help">JSON、JSONL、Markdown、TXT <span>· 最大 32 MB</span>
        {mode!=='operit'&&<><br/>Aru 支持单个对话导出的 .md 文件</>}</span>
      <input type="file" aria-label="选文件，导入聊天记录或 Operit 记忆库" aria-describedby="conversation-upload-help"
        accept=".json,.jsonl,.md,.txt" disabled={busy}
        onChange={event=>{preview(event.target.files[0]);event.target.value='';}}/>
    </label>
    {recognizing&&<button type="button" onClick={cancelRecognition}>取消识别</button>}
    {history.length>0&&<label className="settings-field"><span>最近的导入</span><select disabled={busy} value={job?.id||''}
      onChange={event=>{draft.current=null;selectedId.current=event.target.value;setUndo(null);setJob(history.find(item=>item.id===event.target.value));setStatus('');}}>
      {job&&(job.unstaged||!history.some(item=>item.id===job.id))&&<option value={job.id}>{job.filename}{job.unstaged?' · 待导入':''}</option>}
      {history.filter(item=>!job?.unstaged||item.id!==job.id).map(item=><option key={item.id} value={item.id}>{item.filename} · {item.processed}/{item.total}</option>)}</select></label>}
    {job&&<div className="import-preview">
      <p><strong>{job.filename}</strong> · {job.format==='aru'&&'Aru · '}{job.format==='operit'?'Operit 记忆库':`${job.sessions} 个对话`} · {job.total} 条</p>
      {job.format!=='operit'&&job.status==='completed'&&job.inserted>0&&<p className="import-help">{job.event_boundary_active
        ?(job.summary_choice==='skip'?'已跳过，原话仍可搜索。':'这份文件已归档，尚未加入整理。')+' 点“仅整理此文件”会放行这份文件，只整理其中符合条件的原话。“跳过”保留原话。'
        :job.auto_boundary_originals>0
          ?`这份文件已放行，但有 ${job.auto_boundary_originals} 条原话早于自动摘要启用边界，仍受保护。仅整理此文件不会解除保护。下方“恢复”会放行全库启用边界外的旧原话，不限于这份文件。`
          :'这份文件已放行。'} 本次不会整理其他文件。定时整理和全库“继续”仍独立运行。模型调用可能产生费用。</p>}
      {job.summary_note&&<p className="import-help" aria-live="polite">{job.summary_note}</p>}
      {job.warnings.map((message,index)=><p key={index} className="import-help">{message}</p>)}
      <details><summary>查看内容预览</summary>{job.preview.map((item,index)=><blockquote key={index}>
        <strong>{item.title || (item.role==='user'?'用户':'AI')}</strong><p>{item.text}</p></blockquote>)}</details>
      <progress aria-label="导入进度" max={job.total} value={job.processed}/>
      <p>当前阶段：{job.unstaged?'仅预览，尚未保存':({queued:'等待后台处理',running:'正在导入',completed:'导入结束',paused:'已暂停',interrupted:'已中断，可继续',failed:'导入失败'})[job.task?.status]||(job.status==='completed'?'导入结束':'等待导入')}</p>
      {job.task?.error&&<p className="import-error">{job.task.error}</p>}
      <p>已处理 {job.processed}/{job.total} · 新增 {job.inserted} · 重复 {job.duplicate} · 失败 {job.failed}</p>
      {importProgressSummary(job.task)&&<p className="import-help">{importProgressSummary(job.task)}</p>}
      {job.status!=='completed'&&<label className="settings-toggle"><span><strong>大批量导入</strong>
        <small>适合较大的历史文件。每批最多 250 条；关闭时最多 25 条。长内容会自动缩小批次，暂停在当前批次保存后生效。</small></span>
        <input type="checkbox" role="switch" checked={largeBatch} disabled={busy||running} onChange={event=>setLargeBatch(event.target.checked)}/></label>}
      {job.errors.map(error=><p className="import-error" key={error.entry}>第 {error.entry} 条：{error.message}</p>)}
      <div className="settings-actions">{job.status!=='completed'&&<button type="button" disabled={busy||running||!!undo} onClick={run} aria-label={job.processed?'继续导入':'开始导入'}>{job.processed?'继续':'导入'}</button>}
        {job.unstaged&&<button type="button" disabled={busy} onClick={()=>{draft.current=null;setJob(history[0]||null);setStatus('已取消导入，没有写入记录。');}}>取消导入</button>}
        {running&&<button type="button" disabled={busy||job.task.stop_requested} onClick={pause}>{job.task.stop_requested?'正在暂停…':'暂停'}</button>}
        {job.status==='completed'&&job.format!=='operit'&&job.inserted>0&&
          <><button type="button" disabled={busy||!!undo} onClick={()=>includeInEvents()}>仅整理此文件</button>
          <button type="button" disabled={busy||!!undo||!job.event_boundary_active||job.summary_choice==='skip'} onClick={()=>includeInEvents(true)} aria-label="跳过这份文件，保留原话" title="跳过这份文件，保留原话">跳过</button></>}
        {!job.unstaged&&!running&&!undo&&<button type="button" className="settings-link" disabled={busy} onClick={()=>undoImport()}>撤销这次导入</button>}
      </div>
      {running&&<p className="import-help">导错文件了？暂停后可撤销已写入的内容。</p>}
      {undo?.id===job.id&&<section className="import-undo" aria-label="确认撤销导入">
        <h5>撤销「{undo.filename}」？</h5>
        <p>将移除这份导入记录。{undo.originals>0&&<>将删除 {undo.originals} 条原话，删除后无法直接恢复。</>}
          {undo.archived_scenes>0&&<>将归档 {undo.archived_scenes} 条 Scene。</>}
          {undo.remaining>0&&<>剩余 {undo.remaining} 条尚未写入，会一并取消。</>}</p>
        {undo.duplicate>0&&<p>导入时遇到的 {undo.duplicate} 条重复记录会保留。</p>}
        {undo.kept>0&&<p>另有 {undo.kept} 条已被引用、修改或与其他记录共用，会保留。</p>}
        <div className="settings-actions">
          <button ref={keepButton} type="button" disabled={busy} onClick={()=>setUndo(null)}>保留这次导入</button>
          <button type="button" disabled={busy||running} onClick={()=>undoImport(true)} aria-busy={removing}>
            {removing&&<CircleNotch size={16} className="is-spinning" aria-hidden="true"/>}确认撤销</button>
        </div>
      </section>}
    </div>}
    {Object.keys(tags).length>0&&<p className="import-help">记忆打标：等待 {tags.pending||0} · 完成 {tags.done||0} · 失败 {tags.failed||0} · 因编辑跳过 {tags.stale||0}
      <button className="settings-icon" aria-label="刷新打标进度" title="刷新打标进度" type="button" disabled={busy} onClick={()=>refresh().catch(error=>setStatus(error.message))}><ArrowClockwise size={18} aria-hidden="true"/></button>
      {tags.failed>0&&<>重试 <button className="import-refresh" type="button" disabled={busy} onClick={()=>retryTagging(1)} aria-label="重试一条失败记录" title="重试一条失败记录">一条</button>
        <button className="import-refresh" type="button" disabled={busy} onClick={()=>retryTagging()} aria-label={`重试全部失败记录（${tags.failed} 条）`}>全部</button></>}</p>}
    {tags.failed>0&&<p className="import-help">失败不会自动重试，原文与成功结果保留。模型可能已生成并计费，只是返回格式未通过校验；请先核对错误，再重试 1 条，确认成功后再处理其余失败项。</p>}
    <p role="status" ref={statusRef}>{status}</p>
    {tagErrors.map(item=><p className="import-error" key={item.document_id}>{item.document_id}：{item.error}</p>)}
  </div>;
}
