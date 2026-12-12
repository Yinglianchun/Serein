import {ArrowClockwise,FileArrowUp} from '@phosphor-icons/react';
import {useEffect,useRef,useState} from 'react';
import {importProgressSummary,pipelineReceipt} from '../utils/importProgress.js';

async function request(path='',body) {
  const response=await fetch('/__serein/imports'+path,{method:body?'POST':'GET',
    ...(body?{headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});
  const result=await response.json();
  if(!response.ok)throw new Error(typeof result.detail==='string'?result.detail:'导入服务暂不可用，请检查文件大小和格式后重试。');
  return result;
}

export function ConversationImport({active=true}) {
  const [mode,setMode]=useState('auto'),[tagging,setTagging]=useState(true),[job,setJob]=useState(null);
  const [history,setHistory]=useState([]),[tags,setTags]=useState({}),[status,setStatus]=useState(''),[busy,setBusy]=useState(false);
  const previewing=useRef(false);
  const [dragging,setDragging]=useState(false);
  const [largeBatch,setLargeBatch]=useState(false);
  const running=['queued','running'].includes(job?.task?.status);
  const mounted=useRef(true),polling=useRef(false),statusRef=useRef(null);
  const [tagErrors,setTagErrors]=useState([]);
  useEffect(()=>{setLargeBatch(job?.task?.arguments?.large_batch===true);},[job?.id]);
  async function refresh() {
    const result=await request();if(!mounted.current)return;
    setHistory(result.items);setTags(result.tagging);setTagErrors(result.tagging_errors||[]);
    setJob(current=>result.items.find(item=>item.id===current?.id)||current||result.items.find(item=>['queued','running'].includes(item.task?.status))||result.items[0]||null);
  }
  useEffect(()=>{
    mounted.current=true;
    return()=>{mounted.current=false;};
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
    if(!file || busy || previewing.current)return;
    if(/\.db$/i.test(file.name)){
      setStatus(<>.db 数据库文件不能从聊天导入，文件未上传。恢复 Serein 实例请先停服并保留现有数据副本，详见<a className="settings-link" href="https://github.com/Yinglianchun/Serein/blob/main/docs/deployment-guide.md#8-数据在哪里与如何备份" target="_blank" rel="noreferrer">部署文档</a>。</>);
      window.requestAnimationFrame(()=>statusRef.current?.scrollIntoView?.({block:'nearest'}));
      return;
    }
    if(file.size>32_000_000){setStatus('文件超过 32 MB，请按会话拆分后导入。');return;}
    previewing.current=true;setBusy(true);setStatus('正在上传并识别文件…');
    try {
      const result=await request('/preview',{filename:file.name,content:await file.text(),mode,tagging});
      if(mounted.current){setJob(result);setStatus(result.status==='completed'?'这份文件已处理过，请查看下方导入结果。':'已识别文件。核对预览后点“导入”。');await refresh();}
    }catch(error){if(mounted.current)setStatus(error.message);}finally{previewing.current=false;if(mounted.current)setBusy(false);}
  }
  async function run() {
    if(!job || busy || running)return;
    setBusy(true);setStatus('正在提交后台导入任务…');
    try {
      const task=await request('/'+encodeURIComponent(job.id)+'/continue',{large_batch:largeBatch});
      if(mounted.current){setJob(current=>({...current,task}));setStatus('已提交导入任务，可在上方查看进度。');await refresh();}
    }catch(error){if(mounted.current)setStatus(error.message);}
    finally{if(mounted.current)setBusy(false);}
  }
  async function pause() {
    try{await request('/'+encodeURIComponent(job.id)+'/pause',{});setStatus('将在当前批次保存后暂停。');await refresh();}
    catch(error){if(mounted.current)setStatus(error.message);}
  }
  async function includeInEvents(skip=false) {
    if(!job || busy || job.format==='operit' || (skip&&!job.event_boundary_active))return;
    setBusy(true);setStatus(skip?'正在保存处理边界…':'正在提交后台摘要任务…');
    try{
      const receipt=await request('/'+encodeURIComponent(job.id)+(skip?'/skip-summary':'/summarize'),{});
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
      <p>历史聊天导入后，可立即在后台从头摘要，或暂不处理并跳到末尾；Operit 记忆备份逐条保留为 Scene，正文不改写。</p></div>
    <label className="settings-field"><span>文件类型</span><select disabled={busy} value={mode} onChange={event=>setMode(event.target.value)}>
      <option value="auto">自动识别</option><option value="conversation">聊天记录</option><option value="operit">Operit 记忆库</option></select></label>
    <label className="settings-toggle"><span><strong>Operit 记忆备份导入后自动打标</strong>
      <small>仅为 Operit 记忆补充主域、实体和召回线索，不处理聊天原话。保留正文和已有线索，未配置打标模型时等待。</small></span>
      <input type="checkbox" role="switch" checked={tagging} disabled={busy} onChange={event=>setTagging(event.target.checked)}/></label>
    <label className={'import-upload'+(dragging?' is-dragging':'')}
      onDragOver={event=>{event.preventDefault();if(!busy)setDragging(true);}}
      onDragLeave={()=>setDragging(false)}
      onDrop={event=>{event.preventDefault();setDragging(false);preview(event.dataTransfer.files[0]);}}>
      <FileArrowUp size={32} weight="light" aria-hidden="true"/>
      <strong>{busy?'处理中…':'点击或拖入文件'}</strong>
      <span id="conversation-upload-help">JSON、JSONL、Markdown、TXT <span>· 最大 32 MB</span></span>
      <input type="file" aria-label="选文件，导入聊天记录或 Operit 记忆库" aria-describedby="conversation-upload-help"
        accept=".json,.jsonl,.md,.txt" disabled={busy}
        onChange={event=>{preview(event.target.files[0]);event.target.value='';}}/>
    </label>
    {history.length>0&&<label className="settings-field"><span>最近的导入</span><select disabled={busy} value={job?.id||''}
      onChange={event=>{setJob(history.find(item=>item.id===event.target.value));setStatus('');}}>
      {history.map(item=><option key={item.id} value={item.id}>{item.filename} · {item.processed}/{item.total}</option>)}</select></label>}
    {job&&<div className="import-preview">
      <p><strong>{job.filename}</strong> · {job.format==='operit'?'Operit 记忆库':`${job.sessions} 个对话`} · {job.total} 条</p>
      {job.format!=='operit'&&job.status==='completed'&&job.inserted>0&&<p className="import-help">{job.event_boundary_active
        ?(job.summary_choice==='skip'?'已跳过，原话仍可搜索。':'这份文件已归档，尚未加入整理。')+' 点“摘要”只放行这份文件，从头整理符合条件的原话。“跳过”保留原话。'
        :job.auto_boundary_originals>0
          ?`这份文件已放行，但有 ${job.auto_boundary_originals} 条原话早于自动摘要启用边界，仍受保护。点“继续”不会处理这些原话。下方“恢复”会放行全库启用边界外的旧原话，不限于这份文件。`
          :'这份文件已加入整理池，可继续后台摘要。'} 后台也可能处理其他已入队的原话，模型调用可能产生费用。</p>}
      {job.warnings.map((message,index)=><p key={index} className="import-help">{message}</p>)}
      <details><summary>查看内容预览</summary>{job.preview.map((item,index)=><blockquote key={index}>
        <strong>{item.title || (item.role==='user'?'用户':'AI')}</strong><p>{item.text}</p></blockquote>)}</details>
      <progress aria-label="导入进度" max={job.total} value={job.processed}/>
      <p>当前阶段：{({queued:'等待后台处理',running:'正在导入',completed:'导入结束',paused:'已暂停',interrupted:'已中断，可继续',failed:'导入失败'})[job.task?.status]||'等待导入'}</p>
      {job.task?.error&&<p className="import-error">{job.task.error}</p>}
      <p>已处理 {job.processed}/{job.total} · 新增 {job.inserted} · 重复 {job.duplicate} · 失败 {job.failed}</p>
      {importProgressSummary(job.task)&&<p className="import-help">{importProgressSummary(job.task)}</p>}
      {job.status!=='completed'&&<label className="settings-toggle"><span><strong>大批量导入</strong>
        <small>适合较大的历史文件。每批最多 250 条；关闭时最多 25 条。长内容会自动缩小批次，暂停在当前批次保存后生效。</small></span>
        <input type="checkbox" role="switch" checked={largeBatch} disabled={busy||running} onChange={event=>setLargeBatch(event.target.checked)}/></label>}
      {job.errors.map(error=><p className="import-error" key={error.entry}>第 {error.entry} 条：{error.message}</p>)}
      <div className="settings-actions">{job.status!=='completed'&&<button type="button" disabled={busy||running} onClick={run} aria-label={job.processed?'继续导入':'开始导入'}>{job.processed?'继续':'导入'}</button>}
        {running&&<button type="button" onClick={pause}>暂停</button>}
        {job.status==='completed'&&job.format!=='operit'&&job.inserted>0&&
          <><button type="button" disabled={busy} onClick={()=>includeInEvents()} aria-label={job.event_boundary_active?'立即从头摘要（后台）':'继续后台摘要'}>{job.event_boundary_active?'摘要':'继续'}</button>
          <button type="button" disabled={busy||!job.event_boundary_active||job.summary_choice==='skip'} onClick={()=>includeInEvents(true)} aria-label="跳过这份文件，保留原话" title="跳过这份文件，保留原话">跳过</button></>}</div>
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
