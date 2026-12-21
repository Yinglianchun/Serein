import {Plus} from '@phosphor-icons/react';
import {ModelDiscovery} from "./ModelDiscovery.jsx";
import {useState} from "react";
import {createUuid} from "../utils/createUuid.js";

const goBaseUrl = "https://opencode.ai/inference/go/openai/v1";

export function UpstreamSettings({upstreams,settingsVersion,modelIds=[],assignments={},onChange,onImported,busy,setBusy,setStatus}) {
  const [template,setTemplate]=useState("");
  const edit=(id,patch)=>onChange(upstreams.map(item=>item.id===id?{...item,...patch}:item));
  const editModel=(upstream,index,patch)=>edit(upstream.id,{models:upstream.models.map((model,i)=>i===index?{...model,...patch}:model)});
  async function importTemplate() {
    setBusy(true);setStatus("");
    try {
      const response=await fetch("/__serein/settings/upstreams-template",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({template,expected_version:settingsVersion})});
      if (!response.ok) {
        const result = await response.json().catch(() => ({}));
        const reason = typeof result?.detail === "string" ? result.detail : `请求失败（HTTP ${response.status}）。`;
        throw new Error(`上游未导入。${reason}`);
      }
      onImported(await response.json());setTemplate("");setStatus("上游模板已保存，聊天模型列表已更新。");
    } catch(error){setStatus(error.message);}
    finally{setBusy(false);}
  }
  return <>
    <p className="model-connection-help">每个上游配置一次地址和密钥。客户端显示“上游名 / 模型别名”，别名留空使用模型号；已选为向量或重排的模型不列入聊天选项。</p>
    <p className="model-connection-help">整体保存会检查所有上游：名称、地址，以及每个模型号都需要填完整。无需先拉取模型，可以手动填写；不用的空白模型行请先移除。上游暂时离线也能保存，保存配置不会调用模型。</p>
    <div className="configured-models">{upstreams.map(upstream=><details className="configured-model" key={upstream.id}>
      <summary>{upstream.name || "新上游"}<small>{upstream.models.length} 个模型</small></summary>
      <label className="settings-field"><span>上游名称</span><input required value={upstream.name} onChange={event=>edit(upstream.id,{name:event.target.value})} /></label>
      <label className="settings-field"><span>API Base URL</span><input required type="url" placeholder="https://api.example.com/v1" value={upstream.base_url} onChange={event=>edit(upstream.id,{base_url:event.target.value, ...(event.target.value.trim().replace(/\/$/, '') === goBaseUrl ? {} : {opencode_go_session:false})})} /></label>
      <label className="settings-field"><span>API Key</span><input type="password" autoComplete="new-password" value={upstream.api_key || ""}
        data-upstream-api-key data-upstream-id={upstream.id}
        placeholder={upstream.api_key_configured?"地址不变时留空保留":"本地无认证上游可留空"}
        onChange={event=>edit(upstream.id,{api_key:event.target.value,...(event.target.value?{clear_key:false}:{})})} /></label>
      {(upstream.api_key_configured || upstream.api_key_env) && <label className="settings-toggle"><span>删除已保存的密钥</span><input type="checkbox" role="switch" checked={upstream.clear_key || false} onChange={event=>edit(upstream.id,{clear_key:event.target.checked})} /></label>}
      <label className="settings-field"><span>接口格式</span><select value={upstream.protocol} onChange={event=>edit(upstream.id,{protocol:event.target.value,opencode_go_session:false,prompt_cache:"",prompt_cache_retention:""})}>
        <option value="openai">OpenAI 兼容（Chat Completions / Responses / Embeddings / Rerank）</option><option value="anthropic">Anthropic Messages</option></select></label>
      {upstream.protocol === "openai" && upstream.base_url?.trim().replace(/\/$/, '') === goBaseUrl &&
        <label className="settings-toggle"><span>发送 OpenCode Go 会话标识
          <small>使用客户端提供的稳定会话 ID。客户端未提供时，Serein 无法替 Go 区分会话。</small></span>
          <input type="checkbox" role="switch" checked={upstream.opencode_go_session || false}
            onChange={event=>edit(upstream.id,{opencode_go_session:event.target.checked})} />
        </label>}
      <details><summary>缓存与连接选项</summary>
        <label className="settings-field"><span>密钥环境变量（可选）</span><input value={upstream.api_key_env || ""} onChange={event=>edit(upstream.id,{api_key_env:event.target.value})} /></label>
        <label className="settings-field"><span>提示缓存</span><select value={upstream.prompt_cache || ""} onChange={event=>edit(upstream.id,{prompt_cache:event.target.value,prompt_cache_retention:""})}>
          <option value="">跟随服务商默认值</option>{upstream.protocol==="openai" && <option value="openai">Prompt cache key</option>}<option value="anthropic">Anthropic 自动缓存</option>{upstream.protocol==="anthropic" && <option value="anthropic-explicit">Anthropic 明确断点</option>}</select></label>
        <label className="settings-field"><span>缓存时长</span><select value={upstream.prompt_cache_retention || ""} onChange={event=>edit(upstream.id,{prompt_cache_retention:event.target.value})}>
          <option value="">默认</option>{upstream.prompt_cache==="openai"?<><option value="in-memory">in-memory</option><option value="24h">24 小时</option></>:upstream.prompt_cache?<><option value="5m">5 分钟</option><option value="1h">1 小时</option></>:null}</select></label>
        <label className="settings-field"><span>默认模型名（仅单上游时使用）</span><input value={upstream.default_model || ""} onChange={event=>edit(upstream.id,{default_model:event.target.value})} /></label>
      </details>
      <ModelDiscovery upstream={upstream} onAdd={names=>{
        const models=upstream.models.filter(m=>m.id || m.upstream_model);
        const ids=new Set(modelIds);
        for(const name of names.filter(name=>!models.some(m=>m.upstream_model.trim()===name))){
          const id=ids.has(name)?createUuid():name;ids.add(id);
          models.push({id,upstream_model:name,label:''});
        }
        edit(upstream.id,{models});
      }}/>
      <div className="upstream-models">{upstream.models.map((model,index)=><div className="upstream-model" key={index}>
        <label className="settings-field"><span>上游模型号</span><input required value={model.upstream_model} onChange={event=>editModel(upstream,index,{upstream_model:event.target.value,
          ...(!model.id?{id:createUuid()}:{})})} /></label>
        <label className="settings-field"><span>模型别名（可选）</span><input value={model.label || ""} placeholder="留空使用上游模型号" onChange={event=>editModel(upstream,index,{label:event.target.value})} /></label>
        <details><summary>工具调用兼容</summary>
        <label className="settings-field"><span>工具历史推理字段兼容</span><select disabled={(upstream.protocol || "openai")!=="openai"} value={model.reasoning_content_compat || "auto"} onChange={event=>editModel(upstream,index,{reasoning_content_compat:event.target.value})}>
          <option value="auto">自动（识别 DeepSeek）</option><option value="on">开启（此模型要求 reasoning_content）</option><option value="off">关闭补空</option></select></label>
        <p className="model-connection-help">仅用于 Chat Completions：优先恢复已缓存原文；工具请求或历史含工具调用时，为缺失字段补空。中转隐藏模型名时可手动开启。这不是思考开关，也不能恢复已丢失的推理；关闭只停止补空。请在工具轮次结束后调整，修改设置会切换缓存命名空间。</p>
        </details>
        {upstream.protocol === "anthropic" && <details><summary>推理强度转换</summary>
          <label className="settings-field"><span>reasoning_effort 转换</span><select value={model.reasoning_effort_conversion || "off"} onChange={event=>editModel(upstream,index,{reasoning_effort_conversion:event.target.value})}>
            <option value="off">不转换（默认）</option>
            <option value="manual">固定预算（Manual）</option>
            <option value="proportional">比例预算（Manual）</option>
            <option value="adaptive">自适应（Adaptive）</option>
          </select></label>
          <p className="model-connection-help" aria-live="polite">{({
            manual:"low / medium / high 分别分配 1024 / 4096 / 8192 个思考 token。输出上限需大于所选预算。",
            proportional:"按输出上限的 20% / 50% / 80% 分配，最低 1024。上限为 32768 时，low 分配 6553。上限不超过 1024 时跳过。",
            adaptive:"将 low / medium / high 传给 output_config.effort，由模型决定思考用量。请确认上游支持 adaptive thinking 和 effort。"
          })[model.reasoning_effort_conversion] || "仅对这个模型生效。支持手动思考的模型可选固定或比例预算，支持自适应思考的模型可选 Adaptive。"}</p>
          <p className="model-connection-help">仅转换来自 OpenAI Chat Completions 的 low / medium / high。客户端明确设置的 thinking 优先。强制调用工具、采样参数冲突或预填助手回复时跳过转换。</p>
        </details>}
        {[assignments.embedding,assignments.reranker].includes(model.id)&&<p className="model-connection-help">用于{assignments.embedding===model.id?'向量':'重排'}，不出现在聊天模型列表中。</p>}
        <details><summary>向量与重排选项</summary>
          <label className="settings-field"><span>Reranker 完整地址（可选）</span><input type="url"
            value={model.reranker_endpoint || ""} placeholder="留空时使用 API Base URL + /rerank"
            onChange={event=>editModel(upstream,index,{reranker_endpoint:event.target.value})} /></label>
          <p className="model-connection-help">仅用于重排，与上游 Base URL 使用相同域名、协议和端口。百炼可填其完整的 /reranks 地址。</p>
          <label className="settings-field"><span>向量维度（可留空自动读取）</span><input type="number" min="1" max="65536" value={model.dimension || ""} onChange={event=>editModel(upstream,index,{dimension:Number(event.target.value) || null})} /></label>
          <label className="settings-field"><span>Embedding 查询指令</span><input value={model.query_instruction || ""} onChange={event=>editModel(upstream,index,{query_instruction:event.target.value})} /></label>
          <label className="settings-field"><span>Embedding 文档指令</span><input value={model.document_instruction || ""} onChange={event=>editModel(upstream,index,{document_instruction:event.target.value})} /></label>
        </details>
        <button type="button" onClick={()=>edit(upstream.id,{models:upstream.models.filter((_,i)=>i!==index)})} aria-label="移除此模型" title="移除此模型">移除</button>
      </div>)}</div>
      <div className="settings-actions"><button type="button" onClick={()=>edit(upstream.id,{models:[...upstream.models,{id:"",upstream_model:""}]})} aria-label="添加模型" title="添加模型"><Plus size={16} aria-hidden="true"/> 模型</button>
        <span>上游 · <button type="button" onClick={()=>onChange(upstreams.filter(item=>item.id!==upstream.id))} aria-label="移除上游" title="移除上游">移除</button></span></div>
    </details>)}</div>
    <div className="settings-actions"><button className="upstream-action" type="button" aria-label="添加上游" onClick={()=>onChange([...upstreams,{id:createUuid(),name:"",base_url:"",protocol:"openai",models:[{id:"",upstream_model:""}]}])}><Plus size={16} aria-hidden="true"/> 添加上游</button></div>
    <details className="upstream-template"><summary>从配置模板导入</summary>
      <p className="model-connection-help">粘贴 gateway.upstreams 模板，导入会替换已保存的上游列表。只想新增上游时，请使用上方“添加上游”并保存。可以用 api_key_env 指定服务端环境变量。</p>
      <label className="settings-field"><span>上游 YAML / JSON 配置</span><textarea rows={12} value={template} onChange={event=>setTemplate(event.target.value)} spellCheck={false} /></label>
      <button type="button" disabled={busy || !template.trim()} onClick={importTemplate} aria-label="导入并保存上游" title="导入并保存上游">导入</button>
    </details>
  </>;
}
