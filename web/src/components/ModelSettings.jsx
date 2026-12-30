import { Copy, Question } from "@phosphor-icons/react";
import { useEffect, useRef, useState } from "react";
import { instanceSettings } from "../storage/instanceStore.js";
import {UpstreamSettings} from "./UpstreamSettings.jsx";
import {upstreamModels,taskModelOptions} from "../modelOptions.js";
import {AgentGuide} from './AgentGuide.jsx';
import {PendingMaterials} from './PendingMaterials.jsx';
import {RecallThresholdSettings} from './RecallThresholdSettings.jsx';
import {upstreamsForSave} from '../upstreamSecrets.js';
import {memoryAvailabilitySummary,prepareMemoryIndex,canPrepareIndex,indexSafetySummary,resumeIndex,readIndexStatus} from '../memoryPreparation.js';

const tasks = {writer:"Narrative Writer",embedding:"Embedding",reranker:"Reranker",
  relations:"Scene 关系",dreams:"梦境",narrative_scout:"叙事卷找材料",persona:"心绪/防撤退",
  track_router:"原话 · 归线",image_transcription:"图片转录 / 眼睛（聊天 / 自动摘要）",event_curator:"原话 · 切分",event_writer:"原话 · Event 写作",operit_tagging:"打标",arc_linker:"Event · Arc 归档"};

const taskGroups = [
  {key:"creation",title:"对话与创作",help:"陪伴状态、梦境和叙事内容使用的模型。",tasks:["writer","persona","dreams","narrative_scout"]},
  {key:"retrieval",title:"记忆检索与整理",help:"负责检索、关系判断、打标和归档。",tasks:["embedding","reranker","relations","operit_tagging","arc_linker"]},
  {key:"events",title:"原话自动摘要",help:"从原话归线、读图、切分，再写成 Event。",tasks:["image_transcription","track_router","event_curator","event_writer"]},
];

const taskLinks = {
  image_transcription:{href:"https://www.agnes-ai.com/zh-Hans/docs/agnes-30-flash",label:"Agnes 3.0 Flash（暂时免费）"},
  embedding:{href:"https://cloud.siliconflow.cn/i/NCXr2PLP",label:"硅基流动（邀请链接）"},
  reranker:{href:"https://cloud.siliconflow.cn/i/NCXr2PLP",label:"硅基流动（邀请链接）"},
};

function CopyButton({label,disabled,onClick}) {
  return <button type="button" className="gateway-copy" aria-label={label} title={label}
    disabled={disabled} onClick={onClick}><Copy size={20} aria-hidden="true" /></button>;
}

function GatewayConnection() {
  const origin = window.location.origin;
  const endpoints = [["OpenAI", "/v1"], ["Anthropic", "/anthropic"]];
  const [status, setStatus] = useState("");
  const [working, setWorking] = useState(false);

  async function requestKey(action) {
    const response = await fetch(`/__serein/gateway-key/${action}`, {
      method:"POST", headers:{"Content-Type":"application/json"}, body:"{}", cache:"no-store",
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || "网关暂无法处理这个操作。");
    return payload;
  }

  async function copyText(getText) {
    if (navigator.clipboard?.write && typeof ClipboardItem !== "undefined") {
      const content = getText().then(value => new Blob([value], {type:"text/plain"}));
      await Promise.all([content, navigator.clipboard.write([new ClipboardItem({"text/plain":content})])]);
      return;
    }
    const value = await getText();
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
      return;
    }
    const onCopy = event => {
      event.clipboardData.setData("text/plain", value);
      event.preventDefault();
    };
    document.addEventListener("copy", onCopy);
    try {
      if (!document.execCommand("copy")) throw new Error("浏览器未允许复制，请用 HTTPS 或本机地址打开设置页。");
    } finally {
      document.removeEventListener("copy", onCopy);
    }
  }

  async function copy(label, getText) {
    setWorking(true);
    try {
      await copyText(getText);
      setStatus(`${label}已复制。`);
    } catch (error) {
      setStatus(error.message || "复制失败，请检查浏览器剪贴板权限。");
    } finally {
      setWorking(false);
    }
  }

  async function rotate() {
    if (!window.confirm("更换 Gateway Key 后，旧 Key 和已发放的 MCP OAuth 凭据会失效。聊天客户端需要更新 Key，OAuth 客户端需要重新授权。现在更换吗？")) return;
    setWorking(true);
    try {
      await requestKey("rotate");
      setStatus("Gateway Key 已更换。请复制新 Key 并更新客户端。");
    } catch (error) {
      setStatus(error.message || "无法确认更换结果，请重新复制当前 Key。");
    } finally {
      setWorking(false);
    }
  }

  return <section className="settings-group" aria-label="聊天客户端接入">
    <div className="settings-group__heading"><h3>聊天客户端接入</h3></div>
    {endpoints.map(([name,path])=><div className="settings-field gateway-address" key={name}>
      <span>{name} Base URL</span>
      <div className="gateway-value">
        <code>{origin}<wbr/>{path}</code>
        <CopyButton label={`复制 ${name} 地址`} disabled={working} onClick={()=>copy(name+" Base URL", async()=>origin+path)}/>
      </div>
    </div>)}
    <div className="settings-field gateway-address"><span>Gateway Key</span>
      <div className="gateway-value">
        <code aria-label="密钥已隐藏">••••••••••••</code>
        <CopyButton label="复制 Gateway Key" disabled={working} onClick={()=>copy("Gateway Key", async()=>{
          const {key} = await requestKey("copy");
          if (typeof key !== "string" || !key) throw new Error("未取得 Gateway Key。");
          return key;
        })}/>
        <button type="button" className="settings-link" aria-label="更换 Gateway Key" disabled={working} onClick={rotate}>更换</button>
      </div>
    </div>
    {status && <p role="status">{status}</p>}
  </section>;
}

export function ModelSettings({page,onOpenEventGuide,onOpenPipeline,onOpenCatalog,onOpenAssignments,
  recallThreshold,setRecallThreshold,candidateThresholdDraft,setCandidateThresholdDraft,
  passageDraft,setPassageDraft}) {
  const [config,setConfig]=useState(null);
  const [contextKeepTurns,setContextKeepTurns] = useState(null);
  const [contextTrimDraft,setContextTrimDraft] = useState(null);
  const contextTrimEnabled = contextTrimDraft ?? config?.upstream.context_trim_enabled ?? false;
  const keepTurns = contextKeepTurns ?? config?.upstream.context_keep_turns ?? 20;
  const trimChanged = contextTrimEnabled !== (config?.upstream.context_trim_enabled ?? false)
    || (contextTrimEnabled && Number(keepTurns) !== (config?.upstream.context_keep_turns ?? 20));
  const [trimStatus,setTrimStatus]=useState("");
  const [reuseExistingVectors, setReuseExistingVectors] = useState(false);
  const choiceHelp=useRef(null);
  const [indexDraft,setIndexDraft]=useState({});
  const [cooldownDraft,setCooldownDraft]=useState({});
  const cooldownMode=cooldownDraft.cooldown_mode ?? config?.recall?.cooldown_mode ?? 'rounds';
  const cooldownField=cooldownMode === 'rounds' ? 'cooldown_rounds' : 'cooldown_hours';
  const cooldownDuration=cooldownDraft[cooldownField] ?? config?.recall?.[cooldownField] ?? (cooldownMode === 'rounds' ? 5 : 24);
  const [pipelineDraft,setPipelineDraft]=useState({});
  const embeddingBatchSize=indexDraft.embedding_batch_size ?? config?.recall?.embedding_batch_size ?? 16;
  const embeddingConcurrency=indexDraft.embedding_concurrency ?? config?.recall?.embedding_concurrency ?? 1;
  const embeddingInterval=indexDraft.embedding_min_interval_ms ?? config?.recall?.embedding_min_interval_ms ?? 0;
  const passagesEnabled=passageDraft.passages_enabled ?? config?.recall?.passages_enabled ?? false;
  const passageMinChars=passageDraft.passage_min_chars ?? config?.recall?.passage_min_chars ?? 500;
  const threshold=recallThreshold ?? config?.recall?.direct_threshold ?? 0.65;
  const upstreamForm=useRef(null);
  const [agentDraft,setAgentDraft]=useState(null);
  const [status,setStatus]=useState("");
  const [working,setBusy]=useState(false);
  const [savingCount,setSavingCount]=useState(0);
  const [autoStatus,setAutoStatus]=useState("");
  const [saveErrors,setSaveErrors]=useState({});
  const [dreamDraft,setDreamDraft]=useState({});
  const [taskLimitDraft,setTaskLimitDraft]=useState({});
  const saveQueue=useRef({tail:Promise.resolve(),version:0});
  const savedModelIds=useRef(new Set());
  const busy=working||savingCount>0;
  function rememberCatalog(value) {
    savedModelIds.current=new Set([...value.models,...upstreamModels(value.upstreams || [])].map(model=>model.id));
  }
  const [pendingWork,setPendingWork]=useState(null);
  const pendingCount=pendingWork?.pending_materials?.filter(item=>['open','running'].includes(item.status)).length||0;
  useEffect(()=>{
    let active=true;
    instanceSettings().then(value=>{if(active){rememberCatalog(value);setConfig(value);}}).catch(error=>{if(active)setStatus(error.message);});
    const saved=event=>setConfig(current=>current?{...current,settings_version:event.detail.settings_version,recall:event.detail.recall,features:event.detail.features,pipeline:current.pipeline}:current);
    window.addEventListener('serein:settings-saved',saved);
    return()=>{active=false;window.removeEventListener('serein:settings-saved',saved);};
  },[]);
  useEffect(()=>{
    if(page !== 'configuration')return;
    let active=true, pending=false;
    const poll=async()=>{
      if(document.hidden||pending)return;
      pending=true;
      try {
        const state=await readIndexStatus();
        if(active)setConfig(current=>current?{...current,index_status:state}:current);
      } catch { /* Keep the last observed state; manual refresh reports failures. */ }
      finally{pending=false;}
    };
    poll();
    const timer=window.setInterval(poll,15000);
    return()=>{active=false;window.clearInterval(timer);};
  },[page]);
  async function refreshIndexStatus() {
    const state=await readIndexStatus();
    setConfig(current=>({...current,index_status:state}));
  }
  function saveConfiguration(section,key,value,onSaved) {
    if(working)return;
    const queue=saveQueue.current;
    setSavingCount(count=>count+1);
    setAutoStatus("保存中…");
    queue.version=Math.max(queue.version,config.settings_version);
    queue.tail=queue.tail.then(async()=>{
      try {
        const result=await instanceSettings({expected_version:queue.version,[section]:{[key]:value}});
        queue.version=result.settings_version;
        setConfig(current=>({...current,settings_version:result.settings_version,
          memory_ready:result.memory_ready,index_status:result.index_status,
          [section]:{...current[section],[key]:result[section][key]},
          upstream:{...current.upstream,...(section==='upstream'?{[key]:result.upstream[key]}:{}),
            memory_enabled:result.upstream.memory_enabled}
        }));
        onSaved?.();
        setSaveErrors(current=>{const next={...current};delete next[key];return next;});
        setAutoStatus("已保存");
      } catch(error){setSaveErrors(current=>({...current,[key]:error.message}));}
      finally{setSavingCount(count=>count-1);}
    });
  }
  function option(key,value) {saveConfiguration('upstream',key,value);}
  function chooseModel(key,value) {
    if(value&&!savedModelIds.current.has(value)){
      setConfig(current=>({...current,assignments:{...current.assignments,[key]:value}}));
      setAutoStatus("此模型尚未保存，请先到「模型」页保存上游与模型。");
      return;
    }
    saveConfiguration('assignments',key,value);
  }
  function clearField(setDraft,key,submitted) {
    setDraft(current=>{
      if(current[key]!==submitted)return current;
      const next={...current};delete next[key];return next;
    });
  }
  function saveNumber(section,key,input,saved,setDraft,scale=1) {
    if(input.value===String(saved)){
      setSaveErrors(current=>{const next={...current};delete next[key];return next;});
      setAutoStatus("");
      return;
    }
    if(input.value===''||!input.validity.valid){
      setSaveErrors(current=>({...current,[key]:input.max?`请输入 ${input.min} 到 ${input.max} 之间的有效数字。`:"请输入正整数。"}));
      return;
    }
    const submitted=input.value;
    saveConfiguration(section,key,Number(submitted)/scale,()=>clearField(setDraft,key,submitted));
  }
  function pipelineOption(key,value) {
    setPipelineDraft(current=>({...current,[key]:value}));
    setConfig(current=>({...current,pipeline:{...current.pipeline,[key]:value}}));
  }
  const availableModels=config?[...config.models,...upstreamModels(config.upstreams || [])]:[];
  function changeUpstreams(upstreams) {
    const ids=new Set([...config.models,...upstreamModels(upstreams)].map(model=>model.id));
    setConfig(current=>({...current,upstreams,assignments:Object.fromEntries(Object.entries(current.assignments).map(([key,value])=>[key,ids.has(value)?value:""]))}));
    setStatus("上游设置尚未保存。");
  }
  function modelChanges() {
    const models=config.models.map(({api_key_configured,clear_key,...model})=>{
      if(clear_key)model.api_key="";
      else if(!model.api_key)delete model.api_key;
      if(!model.dimension)delete model.dimension;
      return model;
    });
    return {models,upstreams:upstreamsForSave(config.upstreams || [],upstreamForm.current),assignments:config.assignments};
  }
  async function saveTrim() {
    if (busy || !trimChanged) return;
    setTrimStatus("");
    if (contextTrimEnabled && (!Number.isInteger(Number(keepTurns)) || Number(keepTurns)<1 || Number(keepTurns)>200)) {
      setTrimStatus("保留轮数需填写 1 到 200 之间的整数。");
      return;
    }
    setBusy(true);
    try {
      const result=await instanceSettings({expected_version:config.settings_version,upstream:{
        context_trim_enabled:contextTrimEnabled,
        ...(contextTrimEnabled?{context_keep_turns:Number(keepTurns)}:{})
      }});
      setConfig(current=>({...current,settings_version:result.settings_version,upstream:{
        ...current.upstream,context_trim_enabled:result.upstream.context_trim_enabled,
        context_keep_turns:result.upstream.context_keep_turns
      }}));
      setContextTrimDraft(null);setContextKeepTurns(null);
      setTrimStatus("上下文裁剪已保存。");
    } catch(error){setTrimStatus(error.message);}
    finally{setBusy(false);}
  }
  function importedCatalog(result) {
    rememberCatalog(result);
    const ids=savedModelIds.current;
    setConfig(current=>({...current,settings_version:result.settings_version,models:result.models,upstreams:result.upstreams,
      assignments:{...result.assignments,...Object.fromEntries(Object.entries(current.assignments).filter(([,id])=>ids.has(id)))},
      memory_ready:result.memory_ready,index_status:result.index_status,
      upstream:{...current.upstream,memory_enabled:result.upstream.memory_enabled}}));
  }
  async function saveCatalog(event) {
    event.preventDefault();
    if(busy)return;
    setBusy(true);setStatus("");
    try {
      const result=await instanceSettings({expected_version:config.settings_version,...modelChanges()});
      rememberCatalog(result);
      setConfig(current=>({...current,settings_version:result.settings_version,models:result.models,upstreams:result.upstreams,assignments:result.assignments,
        memory_ready:result.memory_ready,index_status:result.index_status,upstream:{...current.upstream,memory_enabled:result.upstream.memory_enabled}}));
      setStatus("上游、模型与各功能的模型选择已保存。");
    } catch(error){setStatus(error.message);}
    finally{setBusy(false);}
  }
  function eventOption(key,value) {
    setConfig(current=>({...current,assignments:{...current.assignments,[key]:value}}));
  }
  async function saveSummary(event) {
    event.preventDefault();if(busy)return;setBusy(true);setStatus('');
    try {
      const result=await instanceSettings({expected_version:config.settings_version,
        ...modelChanges(),pipeline:pipelineDraft,
        ...(agentDraft!==null?{features:{pipeline_agent:agentDraft}}:{})});
      rememberCatalog(result);
      setConfig(current=>({...current,settings_version:result.settings_version,pipeline:result.pipeline,features:result.features,
        models:result.models,upstreams:result.upstreams,assignments:result.assignments,
        memory_ready:result.memory_ready,index_status:result.index_status,
        upstream:{...current.upstream,memory_enabled:result.memory_ready?current.upstream.memory_enabled:result.upstream.memory_enabled}}));
      setPipelineDraft({});setAgentDraft(null);setStatus('自动摘要设置已保存。');
    } catch(error){setStatus(error.message);}finally{setBusy(false);}
  }
  async function recoverIndex() {
    if(busy || !window.confirm('恢复将授权最多三次索引尝试，可能产生 embedding 费用。请先修正错误；若上次操作中断，请核对提供方用量。'))return;
    setBusy(true);
    try {
      await resumeIndex(config.index_status);
      await refreshIndexStatus();
      setStatus('索引已恢复。未完成队列保留，后台将继续处理。');
    } catch(error){setStatus(error.message);}
    finally{setBusy(false);}
  }
  async function prepare() {
    if(busy)return;
    setReuseExistingVectors(false);
    setBusy(true);setStatus("正在准备路由和记忆向量，这会调用你选择的 embedding 模型…");
    setConfig(current=>({...current,memory_ready:false}));
    try {
      const result=await prepareMemoryIndex({loadSettings:instanceSettings,reuseExistingVectors});
      if(result.config)setConfig(result.config);
      setStatus(result.message);
    } finally{setBusy(false);}
  }
  return <>
    <div role="tabpanel" id="settings-content-models" aria-labelledby="settings-tab-models" aria-hidden={page!=="models"} inert={page!=="models"}>
      {page==="models" && <GatewayConnection />}
      <section className="settings-group" aria-label="上游与模型">
        {config&&<form ref={upstreamForm} onSubmit={saveCatalog}>
      <div className="settings-group__heading"><h3>上游与模型</h3></div>
      <p className="model-connection-help">按上游管理模型，密钥只保存在服务端。模型列表与各功能的模型选择会一起保存，自动摘要的其他设置单独保存。</p>
      <UpstreamSettings settingsVersion={config.settings_version} modelIds={availableModels.map(m=>m.id)} assignments={config.assignments} upstreams={config.upstreams || []} onChange={changeUpstreams} onImported={importedCatalog} busy={busy} setBusy={setBusy} setStatus={setStatus} />
          各功能使用的模型 · <button type="button" className="settings-link" aria-label="分配各功能使用的模型" onClick={onOpenAssignments}>分配</button>
          <div className="settings-actions"><button className="upstream-action" disabled={busy} type="submit" aria-label="保存上游与模型">{busy?"保存中":"保存"}</button></div>
        </form>}
        <p role="status">{status}</p>
      </section>
    </div>
    <div role="tabpanel" id="settings-content-configuration" aria-labelledby="settings-tab-configuration" aria-hidden={page!=="configuration"} inert={page!=="configuration"}>
      <section className="settings-group" aria-label="各功能使用的模型">
        {config&&<form onSubmit={event=>event.preventDefault()} onKeyDown={event=>{
          if(event.key==='Enter'&&event.target.type==='number'&&!event.nativeEvent.isComposing){
            event.preventDefault();event.target.blur();
          }
        }}>
      <div className="settings-group__heading"><h3>基础配置</h3><p>先选择检索模型并准备索引，再开启聊天记忆。</p></div>
      <p className="model-connection-help">这页设置改完后自动保存，数字和文字在离开输入框时保存。上下文裁剪需单独确认。</p>
      <p className="configuration-save-status" role="status">{savingCount>0?"保存中…":Object.keys(saveErrors).length?`有设置未保存：${Object.values(saveErrors).at(-1)}`:autoStatus}</p>
      <div className="model-assignments">{['embedding','reranker'].map(key=><div className="settings-field model-assignment" key={key}>
        <span><label htmlFor={`task-model-${key}`}>{tasks[key]}</label> · <a className="settings-link model-assignment__link" href={taskLinks[key].href} target="_blank" rel="noreferrer">{taskLinks[key].label}</a></span>
        <select id={`task-model-${key}`} aria-label={tasks[key]} value={config.assignments[key] || ''} onChange={event=>chooseModel(key,event.target.value)}>
          <option value="">未选择</option>{taskModelOptions(availableModels,config.assignments,key).map(model=><option key={model.id} value={model.id}>{model.upstream_name}/{model.label || model.model || '新模型'}</option>)}
        </select></div>)}</div>
      <p><button type="button" className="settings-link" onClick={onOpenCatalog}>管理上游与模型</button></p>
      <label className="settings-toggle"><span><strong>聊天时自动带入记忆</strong><small>{memoryAvailabilitySummary(config)}</small></span>
        <input type="checkbox" role="switch" disabled={working||!config.memory_ready} checked={config.upstream.memory_enabled} onChange={event=>option("memory_enabled",event.target.checked)} /></label>
      <label className="settings-toggle"><span><strong>本次准备时复用兼容的旧向量</strong>
        <small>仅同一上游的同一模型（例如只换 Serein 内的别名）、向量设置与维度一致时可复用。上游若原地更换了模型版本，复用可能影响召回准确率；不同模型会重新生成。</small></span>
        <input type="checkbox" role="switch" disabled={busy||!config.assignments.embedding} checked={reuseExistingVectors} onChange={event=>setReuseExistingVectors(event.target.checked)} /></label>
      <div className="settings-actions"><button disabled={busy || !config.assignments.embedding || !canPrepareIndex(config.index_status)} type="button" onClick={prepare}>建立 / 补齐检索索引</button>
        <button type="button" disabled={busy} onClick={async()=>{try{await refreshIndexStatus();}catch(error){setStatus(error.message);}}}>刷新索引状态</button>
        {(config.index_status?.status === 'paused' || config.index_status?.status === 'running') && <button type="button" disabled={busy} onClick={recoverIndex}>修正后恢复索引</button>}
      </div>
      <p role="status">{indexSafetySummary(config.index_status)}</p>
      <p className="model-connection-help">首次使用或更换 Embedding 后准备索引。日常新增、修改记忆由后台处理。</p>
      <details className="settings-menu">
      <summary><span>其他功能使用的模型<small>叙事卷、心绪、梦境、打标与归档</small></span></summary>
      <div className="model-assignment-groups">{taskGroups.filter(group=>group.key!=="events").map(group=><section className="model-assignment-group" key={group.key} aria-labelledby={`model-group-${group.key}`}>
        <div className="model-assignment-group__heading"><h4 id={`model-group-${group.key}`}>{group.title}</h4><p>{group.help}</p></div>
        <div className="model-assignments">{group.tasks.filter(key=>!['embedding','reranker'].includes(key)).map(key=>{
          const link=taskLinks[key];
          const limit=config.anthropic_task_max_tokens?.[key];
          const showLimit=limit!=null&&availableModels.some(model=>model.id===config.assignments[key]&&model.protocol==='anthropic');
          return <div className="settings-field model-assignment" key={key}>
          <span><label htmlFor={`task-model-${key}`}>{tasks[key]}</label>{link&&<> · <a className="settings-link model-assignment__link" href={link.href} target="_blank" rel="noreferrer">{link.label}</a></>}</span>
          <select id={`task-model-${key}`} aria-label={tasks[key]} value={config.assignments[key] || ""} onChange={event=>chooseModel(key,event.target.value)}>
            <option value="">未选择</option>{taskModelOptions(availableModels,config.assignments,key).map(model=><option key={model.id} value={model.id}>{model.upstream_name}/{model.label || model.model || "新模型"}</option>)}
          </select>
          {showLimit&&<label className="settings-field"><span>{tasks[key]}输出上限（tokens）</span>
            <input type="number" min="1" step="1" value={taskLimitDraft[key]??limit}
              onChange={event=>setTaskLimitDraft(current=>({...current,[key]:event.target.value}))}
              onBlur={event=>saveNumber('anthropic_task_max_tokens',key,event.target,limit,setTaskLimitDraft)}/>
          </label>}
        </div>})}</div>
      </section>)}</div>
      <p className="model-connection-help">“打标”为事件和 Scene 补充主域大标签、提取有原文出处的实体，也为长记忆已有的 cues 绑定 passage。已有主域和正文保持不变；实体别名只留作建议。主域与短描述在地下室的“主域边界”管理。</p>
      <p className="model-connection-help">“Event · Arc 归档”为可选任务：先按 Event 正文中的关键词缩小已有 Arc，再让模型判断是否归入。它不读取聊天原话或叙事卷正文，不创建新 Arc；留空即关闭。</p>
      {config.assignments.dreams&&<><label className="settings-field"><span>每日做梦概率（%）</span>
        <input type="number" min="0" max="100" step="1" value={dreamDraft.daily_probability ?? Math.round((config.dream?.daily_probability??0.4)*100)}
          onChange={event=>setDreamDraft(current=>({...current,daily_probability:event.target.value}))}
          onBlur={event=>saveNumber('dream','daily_probability',event.target,Math.round((config.dream?.daily_probability??0.4)*100),setDreamDraft,100)}/>
        <small>每天凌晨 4 点后检查一次；0% 不做梦，100% 有新材料就做梦。最近新建的 Event／Scene 最多 5 条；都没有才读新日记。修改和召回不会成为新材料。</small></label>
      <label className="settings-field"><span>梦境 · 主模型 Prompt</span>
        <textarea rows={8} maxLength={40000} value={dreamDraft.main_prompt ?? config.dream?.main_prompt ?? ''} placeholder="填入聊天主模型的身份、性格和表达设定；留空沿用默认梦境规则。"
          onChange={event=>setDreamDraft(current=>({...current,main_prompt:event.target.value}))}
          onBlur={event=>{const value=event.target.value;if(value!==(config.dream?.main_prompt??''))saveConfiguration('dream','main_prompt',value,()=>clearField(setDreamDraft,'main_prompt',value));}}/>
        <small>作为梦境模型的背景设定，保存后下一次做梦生效。梦境写作规则会一同发送。</small></label></>}
      <label className="settings-toggle"><span><strong>启用 API Writer</strong><small>{config.features.narrative_tools?'已由主模型通过工具读写叙事卷，自动 Writer 已关闭。':'生成预览，确认保存后才写入叙事卷。使用自己的 Agent，可打开“配置”页的接入说明。'}</small></span><input type="checkbox" role="switch" disabled={config.features.narrative_tools} checked={config.upstream.writer_enabled} onChange={event=>option("writer_enabled",event.target.checked)} /></label>
      </details>
      <details className="settings-menu">
      <summary><span>长文分段检索<small>{passagesEnabled?'已开启':'未开启'} · Passage 与起切字数</small></span></summary>
      <label className="settings-toggle"><span><strong>长文分段检索（Passage）</strong>
        <small>帮助找回长 Event / Scene 中的具体细节，避免只匹配整篇主题。预先分段、后台补向量，聊天只读已有索引；独立日记和叙事卷暂不适用。详见“使用说明 → 长文分段”。</small></span>
        <input type="checkbox" role="switch" aria-label="长文分段检索" disabled={working} checked={passagesEnabled}
          onChange={event=>saveConfiguration('recall','passages_enabled',event.target.checked)}/></label>
      <label className="settings-field">长文起切字数（默认 500）
        <input type="number" min="1" max="100000" step="1" disabled={working} value={passageMinChars}
          onChange={event=>setPassageDraft(current=>({...current,passage_min_chars:event.target.value}))}
          onBlur={event=>saveNumber('recall','passage_min_chars',event.target,config.recall?.passage_min_chars??500,setPassageDraft)}/></label>
      <small>有效正文超过此字数才分段，汉字、字母和标点均按字符计。保存后应用于新写入或正文修改的记忆；已有分段保留，不自动全库重切。开启后可点“建立 / 补齐检索索引”一次性补齐旧记忆缺失的分段。</small>
      </details>
      <div className="settings-toggle choice-setting">
        <span>
          <strong><label htmlFor="choice-enabled">{config.choice_provider?.custom?'自定义辅助判断':'Jev 辅助判断'}</label>
            <button type="button" className="choice-help-button" aria-label="了解 Jev 辅助判断"
              aria-haspopup="dialog" aria-controls="choice-help" onClick={()=>choiceHelp.current.showModal()}>
              <Question size={20} aria-hidden="true"/>
            </button>
          </strong>
          <small>开启后，自动召回会把当前消息和候选记忆片段发给{config.choice_provider?.custom?'已配置的服务':' TypeSafe AI'}，判断是否值得想起，最多选两篇。</small>
          {config.choice_provider?.key_configured===false&&<small>服务端未配置密钥，当前沿用原有重排。</small>}
        </span>
        <input id="choice-enabled" type="checkbox" role="switch" disabled={working || savingCount>0}
          checked={config.recall?.choice_enabled??false}
          onChange={event=>saveConfiguration('recall','choice_enabled',event.target.checked)}/>
      </div>
      <dialog id="choice-help" className="choice-help" ref={choiceHelp} aria-labelledby="choice-title"
        onClick={event=>{
          if(event.target!==event.currentTarget)return;
          const {left,right,top,bottom}=event.currentTarget.getBoundingClientRect();
          if(event.clientX<left||event.clientX>right||event.clientY<top||event.clientY>bottom)event.currentTarget.close();
        }}>
        <h3 id="choice-title">{config.choice_provider?.custom?'自定义辅助判断':'接入 Jev'}</h3>
        {config.choice_provider?.custom?
          <p>当前使用自定义服务，费用和密钥以你的服务端配置为准。开启后仍使用该服务。</p>:
          <ol>
            <li><strong>获取密钥</strong>登录 TypeSafe AI，在 <a href="https://console.typesafe.ai/keys" target="_blank" rel="noopener noreferrer">API Keys ↗</a> 创建密钥。</li>
            <li><strong>配置服务端</strong>把密钥填入环境变量 <code>SEREIN_CHOICE_KEY</code>，重启 Serein 服务。</li>
            <li><strong>开启辅助判断</strong>配置好向量检索和重排后，打开「Jev 辅助判断」。请求失败或超时时，仍用原有重排。</li>
          </ol>}
        <p>如果已有 5 美元免费额度，个人日常使用通常够用。按每次输入 1 万个 token 估算，约可用 1.19 万次。新账号目前不赠送额度。<a href="https://typesafe.ai/pricing" target="_blank" rel="noopener noreferrer">查看 Jev 价格 ↗</a></p>
        <footer>
          <button type="button" onClick={()=>choiceHelp.current.close()}>关闭</button>
          <a href="https://typesafe.ai/" target="_blank" rel="noopener noreferrer">打开 Jev 官网 ↗</a>
        </footer>
      </dialog>
      <details className="settings-menu"><summary>自动召回冷却</summary>
        <label className="settings-field">冷却方式<select value={cooldownMode}
          onChange={event=>saveConfiguration('recall','cooldown_mode',event.target.value)}>
          <option value="rounds">按成功对话轮次</option><option value="hours">按小时</option>
        </select></label>
        <label className="settings-field">{cooldownMode==='rounds'?'冷却轮数':'冷却小时数'}
          <input type="number" required min="1" max="10000" step="1" value={cooldownDuration}
            onChange={event=>setCooldownDraft(current=>({...current,[cooldownField]:event.target.value}))}
            onBlur={event=>saveNumber('recall',cooldownField,event.target,config.recall?.[cooldownField]??(cooldownMode==='rounds'?5:24),setCooldownDraft)}/>
        </label>
        <p className="model-connection-help">网关聊天共用冷却，最多保留最近 200 条记忆交付记录。</p>
      </details>
      <details className="settings-menu"><summary><span>索引处理速度<small>每批 {embeddingBatchSize} 条 · 并发 {embeddingConcurrency}</small></span></summary>
        <p>默认每批最多 16 条、同时 1 个向量请求。按提供方的批量与限流要求调整，正文和长文分段共用这些设置；保存后生效。</p>
        <label className="settings-field">向量每批条数<input type="number" min="1" max="64" step="1" disabled={working} value={embeddingBatchSize}
          onChange={event=>setIndexDraft(current=>({...current,embedding_batch_size:event.target.value}))}
          onBlur={event=>saveNumber('recall','embedding_batch_size',event.target,config.recall?.embedding_batch_size??16,setIndexDraft)}/></label>
        <label className="settings-field">向量请求并发数<input type="number" min="1" max="4" step="1" disabled={working} value={embeddingConcurrency}
          onChange={event=>setIndexDraft(current=>({...current,embedding_concurrency:event.target.value}))}
          onBlur={event=>saveNumber('recall','embedding_concurrency',event.target,config.recall?.embedding_concurrency??1,setIndexDraft)}/></label>
        <label className="settings-field">最小请求间隔（毫秒）<input type="number" required min="0" max="60000" step="1" disabled={working} value={embeddingInterval}
          onChange={event=>setIndexDraft(current=>({...current,embedding_min_interval_ms:event.target.value}))}
          onBlur={event=>saveNumber('recall','embedding_min_interval_ms',event.target,config.recall?.embedding_min_interval_ms??0,setIndexDraft)}/></label>
        <p className="model-connection-help">只限制建索引的向量请求，不延迟日常召回。0 为关闭；1500 表示每次请求的开始时间至少相隔 1.5 秒。</p>
        <label className="settings-toggle"><span><strong>加快后台索引追赶</strong><small>有积压时，每轮最多处理 500 条待办，并连续推进；关闭时沿用每轮 100 条、间隔 5 秒。失败暂停和显式恢复规则保持不变。</small></span>
          <input type="checkbox" role="switch" disabled={working} checked={config.recall?.index_catch_up ?? false}
            onChange={event=>saveConfiguration('recall','index_catch_up',event.target.checked)}/></label>
      </details>
      <details className="settings-menu"><summary><span>召回门槛<small>候选范围与最终筛选 · 当前阈值 {threshold}</small></span></summary>
      <RecallThresholdSettings config={config} draft={recallThreshold} setDraft={setRecallThreshold}
        candidateDraft={candidateThresholdDraft} setCandidateDraft={setCandidateThresholdDraft} disabled={working}
        onSaveField={(key,input,fallback)=>saveNumber('recall',key,input,config.recall?.[key]??fallback,
          key==='direct_threshold'?callback=>setRecallThreshold(current=>{const draft=callback({direct_threshold:current});return draft.direct_threshold??null;}):setCandidateThresholdDraft)}/>
      </details>
      <details className="settings-menu"><summary><span>客户端与 Agent 接入<small>Operit 上下文与叙事卷 Agent</small></span></summary>
      <label className="settings-toggle"><span><strong>整理 Operit 注入上下文</strong><small>识别系统前缀、附件和工作区，保留工具续轮的稳定上下文。</small></span><input type="checkbox" role="switch" checked={config.upstream.operit_enabled} onChange={event=>option("operit_enabled",event.target.checked)} /></label>
      <label className="settings-toggle"><span><strong>上下文裁剪</strong><small>仅缩短发送给上游的聊天历史，不删除原话或记忆。客户端已裁剪也可以直接使用。</small></span>
        <input type="checkbox" role="switch" checked={contextTrimEnabled} disabled={busy}
          onChange={event=>{setContextTrimDraft(event.target.checked);setTrimStatus("");}}/></label>
      {(contextTrimEnabled||trimChanged)&&<div className="settings-actions context-trim-actions">
        {contextTrimEnabled&&<label className="settings-field">保留最近对话轮数
          <input type="number" min="1" max="200" step="1" required disabled={busy}
            value={keepTurns} onChange={event=>{setContextKeepTurns(event.target.value);setTrimStatus("");}}/></label>}
        <button type="button" disabled={busy||!trimChanged} onClick={saveTrim}>保存裁剪</button>
      </div>}
      {trimStatus&&<p className="model-connection-help" role="status">{trimStatus}</p>}
          <AgentGuide initial="writer" label="配置 Agent 撰写叙事卷" />
      </details>
          <details className="settings-menu"><summary><span>索引准备说明<small>何时需要准备、复用范围与模型开销</small></span></summary>
            <p>同一模型下，会复用当前有效的正文向量、已有分段和分段向量，只补缺失内容；不会重写记忆，也不会全库重切分段。已有空分段布局同样保留，降低起切门槛后再按也不会自动把旧短文重切。</p>
            <p>但每次仍会重新探测维度、计算路由例句向量、扫描记忆并更新实体索引，会产生模型调用和服务器开销。它不是无成本的刷新，也不是只补缺口的轻量操作。</p>
            <p>更换 Embedding 后会为新模型准备独立索引，正文和分段向量需要重新生成；已保存的共享分段布局可复用，尚未迁入共享布局的旧分段不保证复用。</p>
            <p>首次配置、更换 Embedding、页面提示检索规则需要更新、首次给旧记忆开启 Passage，或确认有缺失向量时再按。按钮读取已保存的模型和 Passage 设置。准备期间会暂时撤下检索就绪标记，失败需重试完成；正常使用时不必反复点击。</p>
          </details>
        </form>}
        <p role="status">{status}</p>
      </section>
    </div>
    <div role="tabpanel" id="settings-content-summary" aria-labelledby="settings-tab-summary" aria-hidden={page!=="summary"} inert={page!=="summary"}>
      <section className="settings-group" aria-label="自动摘要管理"><div className="settings-group__heading"><div className="summary-title"><h3>自动摘要管理</h3><button type="button" className="settings-link" onClick={onOpenEventGuide} aria-label="费用与模型调用说明">费用</button></div><p>开关、模型、输入范围与执行方式在这里统一保存；模型列表与其他功能的模型选择也会一起保存。</p></div>
      {pendingCount>0&&<div className="pending-materials__notice" role="status">有 {pendingCount} 批材料待处理，原话与错误记录已保留。{' '}
        <button type="button" className="settings-link" onClick={()=>{const target=document.getElementById('summary-pending-materials');const panel=document.getElementById('settings-content-summary');if(target&&panel)panel.scrollTop+=target.getBoundingClientRect().top-panel.getBoundingClientRect().top-16;target?.focus({preventScroll:true});}} aria-label="定位待处理材料">定位</button></div>}
      <p className="model-connection-help">Event Writer 要核对原话、人物、因果和修订，再写出自然正文；建议为“原话 · Event 写作”选择理解和写作能力较强的模型。</p>
      <div className="summary-boundary">
        {pendingWork?.auto_boundary_originals>0&&<strong>{pendingWork.auto_boundary_originals.toLocaleString()} 条旧原话未加入整理</strong>}
        <div className="summary-route">查看进度与恢复旧原话
          <button type="button" className="settings-link" onClick={onOpenPipeline} aria-label="去导入页，查看整理进度与恢复旧原话">去导入</button>
        </div>
      </div>
      {config&&<form onSubmit={saveSummary}><fieldset className="model-settings-fields" disabled={busy}>
      <label className="settings-toggle"><span><strong>自动摘要</strong><small>开启并保存后，只自动整理新原话。重新开启不会补做旧原话。</small></span><input type="checkbox" role="switch" checked={config.pipeline.auto_enabled!==false} onChange={event=>pipelineOption('auto_enabled',event.target.checked)}/></label>
      <label className="settings-field"><span>自动 Event 执行方式</span><select value={config.pipeline.execution_mode||'legacy'} onChange={event=>pipelineOption('execution_mode',event.target.value)}>
        {(!config.pipeline.execution_mode||config.pipeline.execution_mode==='legacy')&&<option value="legacy">沿用旧配置（各阶段分别执行）</option>}<option value="api">API</option><option value="agent">Agent</option></select></label>
      <p className="model-connection-help">API 模式选好归线、切分和 Event 写作三个阶段模型即可，无需配置 Agent。“API Writer”只控制叙事卷写作。</p>
      {config.pipeline.execution_mode==='agent'&&<p className="model-connection-help">由已认证的 Agent 执行器领取任务；仅切换此选项不会启动本机 CLI。</p>}
      <div className="model-assignment-groups">{taskGroups.filter(group=>group.key==="events").map(group=><section className="model-assignment-group" key={group.key} aria-labelledby={`model-group-${group.key}`}>
        <div className="model-assignment-group__heading"><h4 id={`model-group-${group.key}`}>阶段模型</h4><p>{group.help}</p></div>
        <div className="model-assignments">{group.tasks.map(key=>{const link=taskLinks[key];return <div className="settings-field model-assignment" key={key}>
          <span><label htmlFor={`task-model-${key}`}>{tasks[key]}</label>{link&&<> · <a className="settings-link model-assignment__link" href={link.href} target="_blank" rel="noreferrer">{link.label}</a></>}</span>
          <select id={`task-model-${key}`} aria-label={tasks[key]} value={config.assignments[key] || ""} onChange={event=>eventOption(key,event.target.value)}>
            <option value="">未选择</option>{taskModelOptions(availableModels,config.assignments,key).map(model=><option key={model.id} value={model.id}>{model.upstream_name}/{model.label || model.model || "新模型"}</option>)}
          </select></div>})}</div>
      </section>)}</div>
      <p className="model-connection-help">重要 Event 请对照原话核对。下方设置按需展开；待处理材料保留在本页。</p>
      <details className="settings-menu">
      <summary><span>调用预算与超时<small>{config.pipeline.max_prompt_chars?.toLocaleString()} 字符 · {config.pipeline.timeout_seconds} 秒</small></span></summary>
      <p className="model-connection-help">“完整提示词字符上限”是最终模型调用保护，可按所用模型上下文提高到 4000000；修改后下一次继续当前批次即可生效。</p>
      {Object.entries({max_prompt_chars:['完整提示词字符上限',8000,4000000],timeout_seconds:['模型读取超时（秒）',30,1800]}).map(([key,[label,min,max]])=>
        <label className="settings-field" key={key}><span>{label}</span><input type="number" min={min} max={max} value={config.pipeline[key] ?? ''} onChange={event=>pipelineOption(key,Number(event.target.value))}/></label>)}
      </details>
      <details className="settings-menu">
      <summary><span>归线与写作<small>Track 回看 {config.pipeline.track_lookback_days??3} 天 · Writer 并发 {config.pipeline.event_writer_concurrency??1}</small></span></summary>
      <div className="summary-settings-notes"><p>有时间按 20 分钟沉默切块；无时间按 20 轮完整问答切块。每块再受字符量限制，保留完整问答和原始编号。时间切块只控制输入，不直接决定 Event 边界。</p>
      <p>只并发 Curator 已冻结计划后的第一轮 Event Writer；Router、Curator、补读与最终结算保持串行。Agent 模式仍一次领取一个 Writer 任务。默认 1。</p>
      <p>默认回看 3 天（72 小时）：归线读取这段时间内实际归入过原话的 Track，不依赖聊天窗口。旧 Event 不按时间过期；同一 Track 超过 8 条 active leaves 时只 defer 该 Track，避免截断候选后误写。天数修改对新批次生效，已冻结任务保持原材料。</p></div>
      {Object.entries({event_writer_concurrency:['Event Writer 首轮并发数',1,8],track_lookback_days:['归线 Track 回看天数',1,365]}).map(([key,[label,min,max]])=>
        <label className="settings-field" key={key}><span>{label}</span><input type="number" min={min} max={max} value={config.pipeline[key] ?? (key==='track_lookback_days'?3:'')} onChange={event=>pipelineOption(key,Number(event.target.value))}/></label>)}
      </details>
      <details className="settings-menu">
      <summary><span>审阅与写入<small>旧 Event 回看{(config.pipeline.event_history_enabled??true)?'已开启':'已关闭'} · 材料取舍与追加规则</small></span></summary>
      <p className="model-connection-help">回看开启时，切分先读旧 Event 正文，需要时再补读原话。</p>
      <label className="settings-toggle"><span><strong>回看旧 Event</strong><small>默认开启。关闭后不加载旧 Event 及其来源候选，新原话只生成新 Event，不续写或合并旧 Event。归线仍可回看 Track，普通聊天的记忆召回不变；保存后用于新批次。</small></span><input type="checkbox" role="switch" checked={config.pipeline.event_history_enabled??true} onChange={event=>pipelineOption('event_history_enabled',event.target.checked)}/></label>
      {[
        ['short_card_enabled','短摘要与精选原话','只用于新建 Event。用几句话写下经过，按原文附上有辨识度的片段。完整原话照常保留。'],
        ['file_continuation_enabled','同一文件跨批续写','“仅整理此文件”时，允许接着上一批的同一件事写。只看本文件的同一会话，需开启“回看旧 Event”。'],
        ['joint_review_enabled','跨线联合审阅','有明确桥接时，让 Curator 一次核对相连的少量 Track；合并 Event 仍须逐字证据。'],
        ['material_review_enabled','逐条材料取舍','让 Curator 标明每条 owned 原话的写作用途，再传给 Writer；来源绑定仍完整保留。'],
        ['round_gate_enabled','普通交流轮次门槛','至少两轮完整交流才进入 Writer；未结束的短段等待后续原话，明确结束的短段跳过。'],
        ['append_protected_enabled','受保护 Event 后续追加','若旧 Event 只因叙事卷或 Scene 引用受保护，后续新经历可追加为新版本；旧正文、标题和召回设置保持原样。'],
      ].map(([key,label,help])=><label className="settings-toggle" key={key}><span><strong>{label}</strong><small>{help}</small></span>
        <input type="checkbox" role="switch" checked={config.pipeline[key]===true}
          onChange={event=>pipelineOption(key,event.target.checked)}/></label>)}</details>
      <details className="settings-menu">
      <summary><span>归线候选实验<small>{config.pipeline.router_compact_cards||config.pipeline.track_candidates_enabled?'有实验项已开启':'默认关闭'} · 精简候选与候选检索</small></span></summary>
      <label className="settings-toggle"><span><strong>精简归线候选（实验）</strong><small>候选卡不附旧原话，本轮原话和最近上下文保留。可减少输入量；省略指代较多时可能影响续接判断。</small></span><input type="checkbox" role="switch" checked={config.pipeline.router_compact_cards ?? false} onChange={event=>pipelineOption('router_compact_cards',event.target.checked)}/></label>
      <label className="settings-toggle"><span><strong>检索归线候选（实验）</strong><small>默认关闭，完整带入回看范围内的旧卡。开启后，近线完整带入，较早的卡由程序检索补充；可能漏接或改变分线。</small></span><input type="checkbox" role="switch" checked={config.pipeline.track_candidates_enabled ?? false} onChange={event=>pipelineOption('track_candidates_enabled',event.target.checked)}/></label>
      {config.pipeline.track_candidates_enabled && <>
        <label className="settings-field"><span>直接带入最近活动的 Track</span><select value={config.pipeline.track_direct_hours ?? 12} onChange={event=>pipelineOption('track_direct_hours',Number(event.target.value))}>{[12,24,48,72].map(hours=><option key={hours} value={hours}>最近 {hours} 小时</option>)}</select></label>
        <label className="settings-field"><span>额外检索候选上限（默认 8 张）</span><input type="number" min="1" max="50" value={config.pipeline.track_candidate_limit ?? 8} onChange={event=>pipelineOption('track_candidate_limit',Number(event.target.value))}/></label>
        <small>使用整批新原文和附近前文，搜索旧卡的标题、续接线索及近期原文；程序排除已直接带入的卡并去重。只筛选本次输入，卡片和原文仍完整保存。对新批次生效，已冻结任务保留原输入。</small>
      </>}
      </details>
      <details className="settings-menu">
      <summary><span>图片与 Agent 接入说明<small>图片兜底、外部执行器与工具开关</small></span></summary>
      <p className="model-connection-help">图片逐张转录后交给切分和 Writer；异步转录失败或图片模型留空时，流水线尝试用归线模型转录；无法读取图片则只保留发送图片的数量。图片转录 API 需支持图片和 JSON；Writer 只读文字与转录，不需要视觉能力。</p>
      <p className="model-connection-help">Agent 模式下，阶段模型选择作为执行提示，执行器需按提示使用相应模型。</p>
      <label className="settings-toggle"><span><strong>自动摘要 Agent 工具</strong><small>允许外部 Agent 领取任务、提交结果和重建计划；与自动摘要开关独立。</small></span><input type="checkbox" role="switch" checked={agentDraft??!!config.features.pipeline_agent} onChange={event=>setAgentDraft(event.target.checked)}/></label>
          <AgentGuide label="指南" />
      </details>
      <div className="settings-actions"><button disabled={busy} type="submit" aria-label="保存自动摘要设置">{busy?"保存中":"保存"}</button></div>
      </fieldset></form>}<p role="status">{status}</p></section>
      {page==='summary'&&<PendingMaterials id="summary-pending-materials" onStatus={setPendingWork}/>}
    </div>
  </>;
}

