import {DownloadSimple} from '@phosphor-icons/react';
import {useEffect,useRef,useState} from 'react';
import {formatSourceTime} from '../utils/sourceTime.js';

const roleNames={user:'你',assistant:'AI',tool:'工具',system:'系统'};
const stageName=role=>({track_router:'归线',event_curator:'切分',event_writer:'Event 写作'}[role?.split(':')[0]]||role||'尚未调用模型');
const dateLabel=value=>formatSourceTime(value,{includeYear:true});

export function displayPipelineReason(reason) {
  return reason==='每张输入图片必须恰有一份 image_transcriptions 转录'
    ?'模型返回的转录条数与输入图片数不符。':reason;
}

function AttemptSummary({attempt}) {
  const stage=stageName(attempt.role);
  const reason=attempt.error==='Upstream returned HTTP 400'
    ?`上游拒绝了${stage}请求（HTTP 400），没有收到模型正文。`:displayPipelineReason(attempt.error);
  return <>{stage}{attempt.attempt?` · 第 ${attempt.attempt} 次记录`:''}{attempt.model&&` · 模型 ${attempt.model}`}
    {attempt.prompt_chars!=null&&` · 请求提示词 ${attempt.prompt_chars.toLocaleString()} 字符`}<br/>
    {reason||'校验通过'}{(attempt.output_chars>0||!reason)&&` · 输出 ${attempt.output_chars??0} 字符`}</>;
}

function Settlement({value,reason}) {
  const stages={not_started:'本批未进入 Writer 写作。',requested:'本批已创建 Writer 任务，尚无写作结果。',returned:'本批已收到 Writer 返回。'};
  const saved=value.reasons.length>0&&reason?.match(/同批已保存 \d+ 条事件/)?.[0];
  return <div className="pending-material__reason"><p>{stages[value.writer_stage]}{saved&&saved+'。'}</p>
    {value.reasons.length?value.reasons.map(row=>{
      const ids=row.source_ids.map(id=>'#'+id).join('、');
      return row.source_ids.length<=8?<p key={row.reason}>原话 {ids} · {row.reason}</p>
        :<details key={row.reason}><summary>{row.source_ids.length} 条原话 · {row.reason}</summary><p>{ids}</p></details>;
    }):<p>{reason?.startsWith('本轮尚有 ')?reason:'旧记录没有单列每条原话的暂缓原因，可展开阶段结果核对。'}</p>}</div>;
}

export function PendingMaterials({work,onChange,onStatus,id}) {
  const [items,setItems]=useState([]),[error,setError]=useState(''),[busy,setBusy]=useState(false),[detail,setDetail]=useState(null);
  const [preview,setPreview]=useState(null),[limit,setLimit]=useState(5000),[notice,setNotice]=useState('');
  const [observedWork,setObservedWork]=useState(null),[loadingId,setLoadingId]=useState(null),[focusRaw,setFocusRaw]=useState(null);
  const [excluded,setExcluded]=useState([]);
  const readSequence=useRef(0),material=useRef(null);
  const workStatus=(work??observedWork)?.status;
  const pipelineNotice={
    queued:'后台整理已排队，本轮结束后可操作。',
    running:'后台正在整理，本轮结束后可操作。',
  }[workStatus];
  const running=Boolean(pipelineNotice);
  async function call(path,body){
    const response=await fetch('/__serein/pipeline/'+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const result=await response.json();if(!response.ok)throw new Error(result.detail||'材料暂未读取，请稍后重试。');return result;
  }
  function accept(result){setItems(result.pending_materials||[]);setObservedWork(result);onStatus?.(result);}
  useEffect(()=>{
    if(work!==undefined){setItems(work?.pending_materials||[]);setObservedWork(work);return;}
    let alive=true,pending=false;
    const refresh=async()=>{
      if(document.hidden||pending)return;
      pending=true;
      try{const result=await call('status');if(alive)accept(result);}
      catch(e){if(alive)setError(e.message);}
      finally{pending=false;}
    };
    refresh();const timer=setInterval(refresh,3000);return()=>{alive=false;clearInterval(timer);};
  },[work,onStatus]);
  useEffect(()=>()=>{readSequence.current++;},[]);
  useEffect(()=>{
    if(!detail||!material.current)return;
    const target=focusRaw===null?material.current:[...material.current.querySelectorAll('[data-raw-id]')].find(node=>node.dataset.rawId===String(focusRaw));
    if(!target)return;
    if(focusRaw!==null){const full=target.querySelector('details');if(full)full.open=true;}
    // Scroll only the reading pane/current settings page, never the horizontal
    // settings carousel or the document underneath it.
    let anchor=target;
    for(let node=target.parentElement;node;node=node.parentElement){
      if(!node.matches('.pending-originals,[role="tabpanel"]'))continue;
      const bounds=anchor.getBoundingClientRect(),frame=node.getBoundingClientRect();
      if(bounds.top<frame.top||bounds.bottom>frame.bottom)node.scrollTop+=bounds.top-frame.top-12;
      anchor=node;
    }
    target.focus({preventScroll:true});
  },[detail,focusRaw]);
  async function read(id,rawId=null){
    setExcluded([]);setPreview(null);setNotice('');
    const sequence=++readSequence.current;setLoadingId(id);setDetail(null);setError('');
    try{const result=await call('pending/'+id);if(sequence===readSequence.current){setFocusRaw(rawId);setDetail(result);}}
    catch(e){if(sequence===readSequence.current)setError(e.message);}
    finally{if(sequence===readSequence.current)setLoadingId(null);}
  }
  async function downloadAttempt(id){
    try{
      const result=await call('attempts/'+id);
      const url=URL.createObjectURL(new Blob([JSON.stringify(result,null,2)],{type:'application/json'}));
      const link=document.createElement('a');link.href=url;link.download='pipeline-attempt-'+id+'.json';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }catch(e){setError(e.message);}
  }
  async function continueWork(message){
    setNotice(message);setDetail(null);
    try{await call('next',{include_recent:true});}
    catch(e){setNotice(message+' 后续整理未启动：'+e.message);}
    const status=await call('status');accept(status);onChange?.(status);
  }
  async function resume(id,replan=false,ignoreIds=null){
    if(busy||running)return;setBusy(true);setError('');setNotice('');
    try{
      const result=await call('resume-pending',ignoreIds
        ?{pending_id:id,batch_id:detail.batch_id,ignore_source_ids:ignoreIds,confirm:'IGNORE_PIPELINE_ORIGINALS'}
        :{pending_id:id,replan});
      if(result.status!=='resumed')throw new Error('整理正在运行，请稍后再试。');
      if(ignoreIds){
        setExcluded([]);
        await continueWork(`已忽略 ${result.ignored_originals} 条原话，剩余 ${result.remaining_originals} 条重新整理。原话已保留。`);
        return;
      }
      await continueWork(replan?'已重建这批材料的整理方案，旧记录保留。':'已恢复这批材料，成功阶段保留。');
    }catch(e){setError(e.message);}finally{setBusy(false);}
  }
  async function resolvePending(){
    if(busy||running||!detail?.resolution)return;
    setBusy(true);setError('');setNotice('');
    try{
      const result=await call('resolve-pending',{pending_id:detail.id,revision:detail.resolution.revision,confirm:'RESOLVE_PROCESSED_PENDING'});
      if(result.status!=='resolved')throw new Error('待办未结清，请重新查看。');
      setNotice(`已结清待办 ${detail.id}，原话和 Event 均保留。`);setDetail(null);setPreview(null);
      const status=await call('status');accept(status);onChange?.(status);
    }catch(e){setError(e.message);}finally{setBusy(false);}
  }
  async function previewRecovery(item,action='split'){
    if(busy||running)return;setBusy(true);setError('');
    try{
      const preview=await call('recovery-preview',{batch_id:item.batch_id,...(action==='skip'?{}:{max_input_chars:Number(limit)})});
      if(action==='skip'&&(item.batch_status==='done')!==Boolean(preview.deferred_revision))
        throw new Error('待办状态已变化，请刷新后重新核对。');
      setPreview({...preview,pending_id:item.id,action});
    }
    catch(e){setError(e.message);}finally{setBusy(false);}
  }
  async function recover(){
    if(busy||running||!preview)return;setBusy(true);setError('');setNotice('');
    try{
      const skip=preview.action==='skip';
      const result=await call(skip?'skip-batch':'rebatch',{batch_id:preview.batch_id,
        ...(preview.deferred_revision?{deferred_revision:preview.deferred_revision}:{}),
        confirm:skip?'SKIP_PIPELINE_BATCH':'REBATCH_PIPELINE_BATCH',...(!skip?{max_input_chars:preview.max_input_chars}:{})});
      if(result.status!==(skip?'skipped_batch':'rebatched'))throw new Error('整理正在运行，请稍后再试。');
      setPreview(null);
      if(skip&&preview.deferred_revision){
        setDetail(null);setNotice(`已手动跳过本批 ${result.skipped_originals} 条原话，原话和已有 Event 保留。`);
        const status=await call('status');accept(status);onChange?.(status);
        return;
      }
      await continueWork(skip?`已跳过这批 ${result.skipped_originals} 条原话的 Event 整理，原话保留。`:`已拆成 ${result.batches} 批，旧计划与模型结果保留。`);
    }catch(e){setError(e.message);}finally{setBusy(false);}
  }
  const open=items.filter(item=>['open','running'].includes(item.status));
  const finished=items.filter(item=>!['open','running'].includes(item.status));
  const units=detail?.ignore_units&&open.some(item=>item.id===detail.id&&item.batch_id===detail.batch_id&&item.status==='open')
    ?detail.ignore_units:[];
  const byFirst=new Map(units.map(unit=>[unit[0],unit]));
  const ignored=new Set(units.filter(unit=>excluded.includes(unit[0])).flat());
  const lastOutput=detail?.last_attempt||detail?.last_error;
  const attempts=(work??observedWork)?.attempts||[];
  const attemptBatch=attempts.length?items.find(item=>item.batch_id===attempts[0].batch_id):null;
  const longest=attemptBatch?.locator?.longest_message;
  return <section id={id} className="settings-group pending-materials" aria-label="待处理材料" tabIndex={-1}><div className="settings-group__heading"><h3>待处理材料</h3>
    <p>先核对是哪段聊天，再处理这一批。这里保留原话、错误输出与已完成步骤，尚未补写的内容不会作为新 Event 保存。</p></div>
    {attempts.length>0&&<details><summary>模型返回与纠错记录</summary>
      {attemptBatch&&<p>本批 {attemptBatch.originals} 条原话，共 {attemptBatch.original_chars.toLocaleString()} 字符
        {longest&&<>{` · 最长一条 ${longest.chars.toLocaleString()} 字符 `}<button type="button" className="settings-link"
          disabled={loadingId===attemptBatch.id} onClick={()=>read(attemptBatch.id,longest.id)} aria-label="查看最长原话" title="查看最长原话">查看</button></>}</p>}
      {attempts.map(attempt=><p key={attempt.id}><AttemptSummary attempt={attempt}/>{' '}
        <button type="button" onClick={()=>downloadAttempt(attempt.id)} className="settings-icon" aria-label="下载返回" title="下载返回"><DownloadSimple size={20} aria-hidden="true"/></button></p>)}
    </details>}
    {!open.length&&<p>暂无待处理材料。</p>}
    {open.length>0&&<p className="pending-materials__notice">有 {open.length} 批材料待处理。下方字符数是原话长度；“本次提示词”还包含规则和候选内容。</p>}
    {open.map(item=>{
      let waitMessage=pipelineNotice;
      if(item.status==='running'&&workStatus!=='queued')waitMessage='本批已在处理中，请等待状态更新。';
      if(busy)waitMessage='正在处理刚才的操作，请稍候…';
      if(!waitMessage&&ignored.size>0&&detail.id===item.id)waitMessage='请在下方核对要忽略的问答，或清空选择。';
      const recoveryDisabled=Boolean(waitMessage);
      return <article key={item.id} className="pending-material" aria-label={`待办 ${item.id}`}
        data-settlement={item.status==='open'&&item.settlement?item.id:undefined} tabIndex={-1}><h4>待办 {item.id} · {item.resume_requires_replan?'已切分，等待后续材料':item.kind==='writing'?'已切分待补写':'待归线／切分修复'}</h4>
      <p>{item.summary||'归线尚未完成'} · {item.originals} 条原话 · {item.original_chars.toLocaleString()} 字符</p>
      {item.locator?.first_raw_id!==undefined&&<>
        <p className="pending-material__meta">{item.locator.timestamp_source==='import_time'?'导入记录时间：':''}{dateLabel(item.locator.first_at)} 至 {dateLabel(item.locator.last_at)}（北京时间）<br/>
          来源：{item.locator.source||'未记录'} · 会话：{item.locator.session_id||'未记录'}<br/>
          首条 raw:{item.locator.first_raw_id} · 末条 raw:{item.locator.last_raw_id}</p>
        {item.locator.preview&&<blockquote className="pending-material__excerpt">{item.locator.preview}</blockquote>}
        {item.locator.longest_message&&<p className="pending-material__meta">最长原话：{roleNames[item.locator.longest_message.role]||item.locator.longest_message.role} · raw:{item.locator.longest_message.id} · {item.locator.longest_message.chars.toLocaleString()} 字符{' '}
          <button type="button" className="settings-link" disabled={loadingId===item.id} onClick={()=>read(item.id,item.locator.longest_message.id)} aria-label="定位这条原话" title="定位这条原话">定位</button></p>}
      </>}
      {item.settlement?<Settlement value={item.settlement} reason={item.reason}/>:item.reason!==item.last_attempt?.error&&<p className="pending-material__reason">{displayPipelineReason(item.reason)}</p>}
      {item.last_attempt&&<p>最后步骤：<AttemptSummary attempt={item.last_attempt}/></p>}
      <p className="pending-material__reason" role="status">{waitMessage||(item.resume_requires_replan?'本批原话全部暂缓。可以等待后续材料，也可以重新切分。':'可以继续整理这批材料。')}</p>
      <div className="settings-actions"><button type="button" disabled={loadingId===item.id} onClick={()=>read(item.id)} aria-label={loadingId===item.id?'正在读取原话…':'查看原话与最后输出'}>{loadingId===item.id?'读取中':'查看'}</button>
        {!item.resume_requires_replan&&<button type="button" disabled={recoveryDisabled} onClick={()=>resume(item.id)} aria-label={item.last_attempt?.error?'从失败步骤继续':'继续整理这批材料'}>继续</button>}
        <button type="button" disabled={recoveryDisabled} onClick={()=>resume(item.id,true)} aria-label={item.kind==='unrouted'?'重新归线':'重新切分，保留归线'}>{item.kind==='unrouted'?'重归线':'重切分'}</button>
        <button type="button" disabled={recoveryDisabled} onClick={()=>previewRecovery(item)} aria-label="按更小材料重新整理" title="按更小材料重新整理">拆分</button>
        {item.can_skip&&<button type="button" disabled={recoveryDisabled} onClick={()=>previewRecovery(item,'skip')} aria-label="跳过本批，保留原话" title="跳过本批，保留原话">跳过</button>}
      </div>
      <p className="pending-material__meta">“查看”可读原话与最后输出，核对全部已处理后可单独结清。“继续”保留成功步骤。重新归线或切分会生成新方案，重新调用模型可能产生费用。</p>
      {preview?.pending_id===item.id&&<div className="pending-recovery" role="region" aria-label={preview.action==='skip'?'确认跳过这批材料':'拆分预览'}>
        {preview.action==='skip'?<><h5>仅跳过这批材料的 Event 整理？</h5><p>共 {preview.originals} 条原话、{preview.original_chars?.toLocaleString()} 字符，将标记为手动跳过。原话和已有 Event 保留；这批原话不会再自动生成 Event。{preview.deferred_revision&&'确认后无法撤销，不会调用模型。'}</p></>:<>
          <label className="settings-field"><span>每批原话字符上限</span><input type="number" min="2000" max="100000" value={limit} onChange={event=>setLimit(event.target.value)}/></label>
          <button type="button" disabled={recoveryDisabled} onClick={()=>previewRecovery(item)} aria-label="更新拆分预览" title="更新拆分预览">预览</button><p>保留完整问答，拆成 {preview.batches} 批；其中 {preview.oversized_batches} 批仍超出目标。</p>
          {preview.batch_chars&&<p>各批原话字符数：{preview.batch_chars.map(value=>value.toLocaleString()).join('、')}。</p>}
          {!preview.can_rebatch&&<p>这批材料无法按当前目标拆成更多完整问答；可调整目标，或重新归线后继续。</p>}
        </>}
        <div className="settings-actions"><button type="button" disabled={recoveryDisabled||(preview.action!=='skip'&&(!preview.can_rebatch||Number(limit)!==preview.max_input_chars))} onClick={recover} aria-label={preview.action==='skip'?'确认仅跳过本批':'确认拆小并整理'}>{preview.action==='skip'?'跳过':'拆分'}</button><button type="button" disabled={busy} onClick={()=>setPreview(null)}>取消</button></div>
      </div>}
    </article>})}
    {finished.length>0&&<details><summary>已处理记录（{finished.length}）</summary>{finished.map(item=><p key={item.id}>待办 {item.id} · {item.status==='resolved_routing'?'已恢复归线':item.status==='resolved_skipped'?'已手动跳过，原话保留':item.resolved_event_ids.length?'已保存／承接为 '+item.resolved_event_ids.join('、'):'已处理'} <button type="button" onClick={()=>read(item.id)} aria-label="查看记录" title="查看记录">查看</button></p>)}</details>}
    {detail&&<section className="pending-material-detail" ref={material} tabIndex={-1} aria-label={`待办 ${detail.id} 的原话与最后输出`}>
      <header><h4>待办 {detail.id} 的原话与最后输出</h4><button type="button" onClick={()=>{readSequence.current++;setDetail(null);}} aria-label="收起材料" title="收起材料">收起</button></header>
      {detail.settlement&&!detail.resolution?<Settlement value={detail.settlement} reason={detail.reason}/>:<p>{displayPipelineReason(detail.reason)}</p>}
      {detail.resolution&&open.some(item=>item.id===detail.id&&item.batch_id===detail.batch_id&&item.status==='open')&&
        <div className="pending-recovery">
          <p>本批原话均已处理。已关联 Event {detail.resolution.settled} 条，自动跳过 {detail.resolution.skipped} 条，手动跳过 {detail.resolution.manual_skip} 条。</p>
          <p>只结清这份待办，保留原话和已有 Event，不重新整理或调用模型。</p>
          <button type="button" disabled={busy||running} onClick={resolvePending}>确认结清这份待办</button>
        </div>}
      <h5>这一批原话</h5>
      <p className="pending-material__meta">按原话顺序展示，长消息可展开全文。{detail.originals??detail.messages.length} 条 · {detail.original_chars?.toLocaleString()??'—'} 字符。</p>
      {units.length>0&&<p className="pending-material__reason">混入了客户端指令？勾选要忽略的问答，同一轮的回复会一起选中。确认前可取消勾选。</p>}
      <div className="pending-originals" data-selectable={units.length>0}>{detail.messages.map((message,index)=><article key={message.id??index} data-raw-id={message.id}
        className={ignored.has(message.id)?'pending-excluded':undefined} tabIndex={-1}>
        {byFirst.has(message.id)&&<label className="pending-exclusion">
          <input type="checkbox" disabled={busy||running} checked={ignored.has(message.id)}
            aria-label={`忽略从原话 ${message.id} 开始的这轮问答`}
            onChange={event=>{const checked=event.target.checked;
              setExcluded(current=>checked?[...current,message.id]:current.filter(id=>id!==message.id));}}/>
          忽略这轮 · {byFirst.get(message.id).length} 条
        </label>}
        <header><strong>{roleNames[message.role]||message.role||'原话'} · raw:{message.id??'—'}</strong><span>{dateLabel(message.created_at)}{message.metadata?.timestamp_source==='import_time'?' · 导入记录时间':''}</span></header>
        {(message.content||'').length>1200?<details><summary>{message.content.slice(0,160)}… · 展开完整原话（{message.content.length.toLocaleString()} 字符）</summary><pre>{message.content}</pre></details>:<pre>{message.content||'（此条没有文字正文）'}</pre>}
      </article>)}</div>
      {ignored.size>0&&<div className="pending-recovery" role="region" aria-label="核对要忽略的问答">
        <p role="status">已选 {excluded.length} 轮，共 {ignored.size} 条原话（编号 {[...ignored].join('、')}）。</p>
        {excluded.length===units.length?<p>请至少保留一轮。若整批都不需要整理，请清空选择，使用待办上的“跳过”。</p>
          :<p>确认后，这些原话仍可查阅，但不再参与 Event 整理，无法撤销。其余 {units.length-excluded.length} 轮会重新归线，可能产生模型费用。</p>}
        <div className="settings-actions">
          <button type="button" disabled={busy||running||excluded.length===units.length} onClick={()=>resume(detail.id,false,[...ignored])}>确认忽略并继续</button>
          <button type="button" className="settings-link" disabled={busy} onClick={()=>setExcluded([])}>清空选择</button>
        </div>
      </div>}
      <h5>{lastOutput?.error?'最后一次错误输出':'最后一次模型输出'}</h5>
      {lastOutput?<><p>{stageName(lastOutput.role)} · {displayPipelineReason(lastOutput.error)||'已返回结果'}{lastOutput.created_at?` · ${dateLabel(lastOutput.created_at)}`:''}</p>
        {lastOutput.output_text?<pre className="pending-output">{lastOutput.output_text}</pre>:<p>这次没有收到模型输出正文，错误记录已保留。</p>}</>:<p>这批还没有模型返回记录。</p>}
      {detail.last_error&&detail.last_error.id!==lastOutput?.id&&<details><summary>查看上一次错误</summary>
        <p>{stageName(detail.last_error.role)} · {displayPipelineReason(detail.last_error.error)}</p>
        {detail.last_error.output_text&&<pre className="pending-output">{detail.last_error.output_text}</pre>}</details>}
      <details className="settings-disclosure"><summary>阶段结果与技术记录</summary><p>批次编号：<code>{detail.batch_id||'未记录'}</code> · 已保留 {detail.jobs?.filter(job=>job.output!==null).length??0} 个阶段结果。</p><pre className="pending-output">{JSON.stringify(detail,null,2)}</pre></details>
    </section>}
    {notice&&<p role="status">{notice}</p>}
    {error&&<p role="status">{error}</p>}
  </section>;
}
