import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join,resolve,sep} from 'node:path';
import {pathToFileURL,fileURLToPath} from 'node:url';
import {build,stop} from 'esbuild';
import {JSDOM} from 'jsdom';

async function withModelSettings(run,initial={}) {
  const dom=new JSDOM('<div id="root"></div>',{url:'https://synthetic.invalid'});
  const previous=new Map();
  for(const key of ['window','document','navigator','HTMLElement','HTMLInputElement','Event','CustomEvent','Node']){
    previous.set(key,Object.getOwnPropertyDescriptor(globalThis,key));
    Object.defineProperty(globalThis,key,{value:dom.window[key],configurable:true});
  }
  const nativeFetch=globalThis.fetch,nativeChannel=globalThis.MessageChannel;
  const channels=[];
  globalThis.MessageChannel=class extends nativeChannel {constructor(){super();channels.push(this);}};
  globalThis.IS_REACT_ACT_ENVIRONMENT=true;
  const state={settings_version:4,identity:{user_name:'User',ai_name:'AI'},models:[],upstreams:[],assignments:{},features:{},
    upstream:{memory_enabled:false,writer_enabled:false,operit_enabled:false},recall:{},
    pipeline:{auto_enabled:false,execution_mode:'legacy',max_prompt_chars:200000,timeout_seconds:600,
      event_writer_concurrency:1,track_lookback_days:3,joint_review_enabled:false,material_review_enabled:false,
      round_gate_enabled:false,append_protected_enabled:false,future_read_only_field:'unknown'},
    dream:{daily_probability:.4,main_prompt:''},index_status:{status:'ready'},memory_ready:false};
  Object.assign(state,structuredClone(initial));
  const clipboard = [], keyActions = [];
  Object.defineProperty(navigator, 'clipboard', {value:{writeText:async value=>clipboard.push(value)}});
  window.confirm = ()=>true;
  const saves=[];
  let rejectNext=false;
  globalThis.fetch=async(url,options={})=>{
    if(url==='/__serein/pipeline/status')return {ok:true,json:async()=>({pending_materials:[]})};
    if(url==='/__serein/settings/index-status')return {ok:true,json:async()=>structuredClone(state.index_status)};
    if(url==='/__serein/settings/upstreams-template'){
      const body=JSON.parse(options.body);
      assert.equal(body.expected_version,state.settings_version);
      state.upstreams=JSON.parse(body.template).upstreams;
      state.models=[];state.settings_version++;
      return {ok:true,json:async()=>structuredClone(state)};
    }
    if (url.startsWith('/__serein/gateway-key/')) {
      assert.equal(options.method,'POST');
      keyActions.push(url.split('/').at(-1));
      return {ok:true,json:async()=>url.endsWith('/copy')?{key:'synthetic-clipboard-key'}:{status:'rotated'}};
    }
    assert.equal(url,'/__serein/settings');
    if(options.method==='PATCH'){
      const body=JSON.parse(options.body);saves.push(body);
      assert.equal(body.expected_version,state.settings_version);
      // Reproduce an older server that returns fields it cannot accept in PATCH.
      for(const key of Object.keys(body.pipeline||{}))assert(['execution_mode','max_prompt_chars','timeout_seconds','event_history_enabled','file_continuation_enabled','short_card_enabled'].includes(key));
      if(rejectNext){rejectNext=false;return {ok:false,status:409,json:async()=>({detail:'synthetic save conflict'})};}
      const next={...state,...body,assignments:{...state.assignments,...body.assignments},pipeline:{...state.pipeline,...body.pipeline}};
      const known=new Set([...next.models,...next.upstreams.flatMap(item=>item.models)].map(item=>item.id));
      if(Object.values(next.assignments).some(value=>value&&!known.has(value)))
        return {ok:false,status:400,json:async()=>({detail:'A selected model is missing'})};
      if(next.pipeline.execution_mode==='api'&&['track_router','event_curator','event_writer'].some(role=>!next.assignments[role]))
        return {ok:false,status:400,json:async()=>({detail:'Missing API stage model'})};
      // The replacement embedding has no prepared index in this synthetic fixture.
      if(next.assignments.embedding!==state.assignments.embedding){
        state.memory_ready=false;state.upstream.memory_enabled=false;
      }
      for(const key of ['upstreams','models'])if(key in body)state[key]=body[key];
      for(const key of ['assignments','recall','upstream','pipeline','dream','anthropic_task_max_tokens']){
        if(body[key])Object.assign(state[key],body[key]);
      }
      state.settings_version++;
    }
    return {ok:true,json:async()=>structuredClone(state)};
  };
  const directory=await mkdtemp(join(tmpdir(),'serein-model-save-'));
  let root,app;
  try{
    const output=await build({stdin:{contents:`
      import React,{act,useState} from 'react';import {createRoot} from 'react-dom/client';
      import {ModelSettings} from './src/components/ModelSettings.jsx';
      export {act};export let setPage,setThreshold;
      function Harness(){const [page,changePage]=useState('models'),[threshold,changeThreshold]=useState(null),
        [candidates,setCandidates]=useState({}),[passages,setPassages]=useState({});
        setPage=changePage;setThreshold=changeThreshold;
        return <ModelSettings page={page} recallThreshold={threshold} setRecallThreshold={changeThreshold}
          candidateThresholdDraft={candidates} setCandidateThresholdDraft={setCandidates}
          passageDraft={passages} setPassageDraft={setPassages}/>;}
      export function mount(){const root=createRoot(document.getElementById('root'));root.render(<Harness/>);return root;}
    `,resolveDir:fileURLToPath(new URL('..',import.meta.url)),loader:'jsx'},jsx:'automatic',bundle:true,platform:'node',format:'esm',write:false,
      define:{'process.env.NODE_ENV':'"development"','import.meta.env.BASE_URL':'"/"'}});
    const path=join(directory,'bundle.mjs');await writeFile(path,output.outputFiles[0].text);
    app=await import(pathToFileURL(path));
    await app.act(async()=>{root=app.mount();});
    const button=text=>[...document.querySelectorAll('button')].find(node=>(node.getAttribute("aria-label")||node.textContent)===text);
    const field=text=>[...document.querySelectorAll('label')].find(node=>node.textContent.startsWith(text)).querySelector('input,select');
    const type=async(label,value)=>app.act(async()=>{
      const input=field(label);Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,value);
      input.dispatchEvent(new Event('input',{bubbles:true}));
    });
    const click=async(text)=>app.act(async()=>{button(text).click();});

    await run({app,state,saves,field,type,click,clipboard,keyActions,rejectNextSave:()=>{rejectNext=true;}});
  }finally{
    if(root)await app.act(async()=>root.unmount());
    dom.window.close();delete globalThis.IS_REACT_ACT_ENVIRONMENT;
    globalThis.fetch=nativeFetch;globalThis.MessageChannel=nativeChannel;
    for(const channel of channels){channel.port1.close();channel.port2.close();}
    for(const [key,descriptor] of previous){if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];}
    assert(resolve(directory).startsWith(resolve(tmpdir())+sep));
    await rm(directory,{recursive:true,force:true});await stop();
  }
}

test('only Anthropic tagging and Scene relations expose independent output limits',async()=>{
  await withModelSettings(async({app,field,type,saves,state})=>{
    await app.act(async()=>app.setPage('configuration'));
    const edit=async(label,value)=>{
      await type(label,value);
      await app.act(async()=>field(label).dispatchEvent(new window.FocusEvent('focusout',{bubbles:true})));
    };
    assert.equal(field('打标输出上限').value,'4096');
    assert.equal(field('Scene 关系输出上限').value,'4096');
    assert.equal(document.body.textContent.includes('梦境输出上限'),false);
    await edit('打标输出上限','5200');
    await edit('Scene 关系输出上限','2700');
    assert.deepEqual(saves,[
      {expected_version:4,anthropic_task_max_tokens:{operit_tagging:5200}},
      {expected_version:5,anthropic_task_max_tokens:{relations:2700}},
    ]);
    assert.deepEqual(state.anthropic_task_max_tokens,{operit_tagging:5200,relations:2700});
    await app.act(async()=>{
      const selector=document.getElementById('task-model-relations');
      selector.value='other';selector.dispatchEvent(new Event('change',{bubbles:true}));
    });
    assert.equal(document.body.textContent.includes('Scene 关系输出上限'),false);
    assert.equal(field('打标输出上限').value,'5200');
  },{
    upstreams:[{id:'first',name:'A',base_url:'https://a.invalid/v1',protocol:'anthropic',models:[{id:'native',upstream_model:'native'}]},
               {id:'second',name:'B',base_url:'https://b.invalid/v1',protocol:'openai',models:[{id:'other',upstream_model:'other'}]}],
    assignments:{operit_tagging:'native',relations:'native',dreams:'native'},
    anthropic_task_max_tokens:{operit_tagging:4096,relations:4096}
  });
});

test('catalog saves tolerate incompatible pipeline fields and preserve pending configuration edits',async()=>{
  await withModelSettings(async({app,state,saves,field,type,click,clipboard,keyActions,rejectNextSave})=>{
    assert.deepEqual(keyActions,[]);
    for(const label of ['复制 OpenAI 地址','复制 Anthropic 地址','复制 Gateway Key']){
      const control=document.querySelector(`button[aria-label="${label}"]`);
      assert(control.querySelector('svg') && !control.textContent.trim());
      assert.equal(control.title,label);
    }
    await click('复制 OpenAI 地址');
    await click('复制 Anthropic 地址');
    await click('复制 Gateway Key');
    await click('更换 Gateway Key');
    assert.deepEqual(clipboard,['https://synthetic.invalid/v1','https://synthetic.invalid/anthropic','synthetic-clipboard-key']);
    assert.deepEqual(keyActions,['copy','rotate']);
    assert.doesNotMatch(document.body.textContent,/synthetic-clipboard-key/);
    await click('添加上游');
    await type('上游名称','Synthetic');await type('API Base URL','https://synthetic.invalid/v1');
    await type('上游模型号','synthetic-model');await type('API Key','synthetic-key');
    // An unrelated invalid recall draft and a pending pipeline edit must not block catalog saving.
    await app.act(async()=>{app.setPage('summary');app.setThreshold('invalid');});
    await app.act(async()=>{const select=field('自动 Event 执行方式');select.value='agent';select.dispatchEvent(new Event('change',{bubbles:true}));});
    await app.act(async()=>{app.setPage('models');});
    await click('保存上游与模型');
    assert.equal(saves.length,1);
    assert.deepEqual(Object.keys(saves[0]).sort(),['expected_version','models','upstreams','assignments'].sort());
    assert.equal(state.upstreams[0].models[0].upstream_model,'synthetic-model');
    assert.equal(state.upstreams[0].api_key,'synthetic-key');
    assert.equal(state.pipeline.execution_mode,'legacy');assert.equal(state.pipeline.auto_enabled,false);
    assert.match(document.body.textContent,/上游、模型与各功能的模型选择已保存/);
    assert.equal(field('自动 Event 执行方式').value,'agent');
    assert.equal(field('最终筛选阈值').value,''); // invalid draft remains unsaved

    await app.act(async()=>{app.setPage('summary');app.setThreshold(null);});
    rejectNextSave();
    await click('保存自动摘要设置');
    assert.equal(state.pipeline.execution_mode,'legacy');
    await click('保存自动摘要设置');
    assert.deepEqual(saves.at(-1).pipeline,{execution_mode:'agent'});
    assert.equal(state.pipeline.execution_mode,'agent');assert.equal(state.pipeline.auto_enabled,false);
    await click('保存自动摘要设置');
    assert.deepEqual(saves.at(-1).pipeline,{}); // successful save clears only the submitted draft
    await type('模型读取超时（秒）','900');
    await click('保存自动摘要设置');
    assert.deepEqual(saves.at(-1).pipeline,{timeout_seconds:900});
    assert.equal(state.pipeline.timeout_seconds,900);
    assert.equal([...document.querySelectorAll('label')].some(node=>node.textContent.startsWith('减小输入')),false);
    assert.match(document.querySelector('#settings-content-summary').textContent,/切分先读旧 Event 正文，需要时再补读原话/);
    assert.equal(document.querySelector('#settings-content-configuration').textContent.includes('自动 Event 执行方式'),false);
    assert.equal(field('回看旧 Event').checked,true);
    await app.act(async()=>{field('回看旧 Event').click();});
    await click('保存自动摘要设置');
    assert.deepEqual(saves.at(-1).pipeline,{event_history_enabled:false});
    assert.equal(state.pipeline.event_history_enabled,false);
    await app.act(async()=>{field('回看旧 Event').click();});
    await click('保存自动摘要设置');
    assert.deepEqual(saves.at(-1).pipeline,{event_history_enabled:true});
    assert.equal(field('同一文件跨批续写').checked,false);
    await app.act(async()=>{field('同一文件跨批续写').click();});
    await click('保存自动摘要设置');
    assert.deepEqual(saves.at(-1).pipeline,{file_continuation_enabled:true});
    assert.equal(field('短摘要与精选原话').checked,false);
    await app.act(async()=>{field('短摘要与精选原话').click();});
    await click('保存自动摘要设置');
    assert.deepEqual(saves.at(-1).pipeline,{short_card_enabled:true});
  });
});

const eventTasks=['image_transcription','track_router','event_curator','event_writer'];
test('configuration autosaves only the edited value, retaining drafts on failure',async()=>{
  await withModelSettings(async({app,state,saves,field,type,rejectNextSave})=>{
    await app.act(async()=>{app.setPage('configuration');});
    const blur=async label=>app.act(async()=>{
      field(label).dispatchEvent(new window.FocusEvent('focusout',{bubbles:true}));
    });
    await type('冷却轮数','9');
    assert.equal(saves.length,0);
    rejectNextSave();await blur('冷却轮数');
    assert.equal(state.recall.cooldown_rounds,undefined);
    assert.equal(field('冷却轮数').value,'9');
    assert.match(document.querySelector('.configuration-save-status').textContent,/未保存/);
    await type('向量请求并发数','5');await blur('向量请求并发数');
    assert.equal(saves.length,1);
    await blur('冷却轮数');
    assert.deepEqual(saves.at(-1),{expected_version:4,recall:{cooldown_rounds:9}});
    assert.equal(state.recall.cooldown_rounds,9);
    assert.equal(field('向量请求并发数').value,'5');
    assert(![...document.querySelectorAll('button')].some(node=>node.textContent==='保存配置'));
  });
});

function replacementState() {
  return {upstreams:[{id:'synthetic',name:'Synthetic',base_url:'https://synthetic.invalid/v1',protocol:'openai',api_key_configured:true,
    models:[{id:'old-model',upstream_model:'old-model'},{id:'embedding',upstream_model:'embedding'},{id:'reranker',upstream_model:'reranker'}]}],
    assignments:Object.fromEntries([...eventTasks,'writer','persona','dreams','narrative_scout','relations','operit_tagging','arc_linker'].map(role=>[role,'old-model']).concat([['embedding','embedding'],['reranker','reranker']])),
    pipeline:{auto_enabled:true,execution_mode:'api',max_prompt_chars:200000,timeout_seconds:600}};
}

test('template import keeps valid draft bindings and pending summary edits without restoring removed models',async()=>{
  const initial=replacementState();
  initial.upstreams[0].models.push({id:'keep',upstream_model:'keep'},{id:'remove',upstream_model:'remove'});
  await withModelSettings(async({app,state,saves,field,type,click})=>{
    await app.act(async()=>{app.setPage('summary');});
    await type('模型读取超时（秒）','900');
    const select=role=>document.querySelector('#settings-content-summary #task-model-'+role);
    await app.act(async()=>{
      for(const [role,id] of [['track_router','keep'],['event_writer','remove']]){
        select(role).value=id;select(role).dispatchEvent(new Event('change',{bubbles:true}));
      }
      app.setPage('models');
    });
    const incoming=structuredClone(state.upstreams);
    incoming[0].models.pop();
    await app.act(async()=>{
      const area=document.querySelector('.upstream-template textarea');
      Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype,'value').set.call(area,JSON.stringify({upstreams:incoming}));
      area.dispatchEvent(new Event('input',{bubbles:true}));
    });
    await click('导入并保存上游');
    assert.match(document.body.textContent,/上游模板已保存/);
    await app.act(async()=>{app.setPage('summary');});
    assert.equal(field('模型读取超时（秒）').value,'900');
    assert.equal(select('track_router').value,'keep');
    assert.equal(select('event_writer').value,'old-model');
    await click('保存自动摘要设置');
    assert.equal(saves.at(-1).expected_version,5);
    assert.deepEqual(saves.at(-1).pipeline,{timeout_seconds:900});
    assert.equal(state.assignments.track_router,'keep');
    assert.equal(state.assignments.event_writer,'old-model');
  },initial);
});

test('index preparation becomes available after the manual backoff expires',async()=>{
  const initial=replacementState();
  initial.index_status={status:'backoff',operation:'serein.configured_models.prepare_selected',retry_at:Date.now()/1000+60};
  await withModelSettings(async({app,state,click})=>{
    await app.act(async()=>{app.setPage('configuration');});
    const button=()=>[...document.querySelectorAll('button')].find(el=>el.textContent==='建立 / 补齐检索索引');
    assert.equal(button().disabled,true);
    state.index_status.retry_at=Date.now()/1000-1;
    await click('刷新索引状态');
    assert.equal(button().disabled,false);
    state.index_status.operation='serein.recall.worker.update_pending';
    await click('刷新索引状态');
    assert.equal(button().disabled,true);
  },initial);
});

test('changing a saved embedding only patches its assignment and respects the returned index state',async()=>{
  const initial=replacementState();
  initial.memory_ready=true;
  initial.upstream={memory_enabled:true,writer_enabled:false,operit_enabled:false};
  initial.upstreams[0].models.push({id:'unprepared-embedding',upstream_model:'unprepared-embedding'});
  await withModelSettings(async({app,state,saves,field})=>{
    await app.act(async()=>{app.setPage('configuration');});
    await app.act(async()=>{
      const select=document.querySelector('#task-model-embedding');select.value='unprepared-embedding';
      select.dispatchEvent(new Event('change',{bubbles:true}));
    });
    assert.deepEqual(saves[0],{expected_version:4,assignments:{embedding:'unprepared-embedding'}});
    assert.equal(state.memory_ready,false);
    assert.equal(field('聊天时自动带入记忆').disabled,true);
    assert.equal(field('聊天时自动带入记忆').checked,false);
  },initial);
});

for(const saveButton of ['保存上游与模型','保存自动摘要设置']) {
  test(`${saveButton} replaces a removed model and every task assignment in one request`,async()=>{
    await withModelSettings(async({app,state,saves,click})=>{
      const change=async(select,value)=>app.act(async()=>{select.value=value;select.dispatchEvent(new Event('change',{bubbles:true}));});
      await click('添加模型');
      await app.act(async()=>{
        const input=[...document.querySelectorAll('input')].find(node=>node.closest('label')?.textContent==='上游模型号'&&!node.value);
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'new-model');
        input.dispatchEvent(new Event('input',{bubbles:true}));
      });
      const newId=[...document.querySelector('#task-model-writer').options].find(option=>option.textContent==='Synthetic/new-model').value;
      const roles=Object.keys(state.assignments).filter(role=>!['embedding','reranker'].includes(role));
      // Select the replacement before removing the old model; dirty summary choices must not be resurrected.
      for(const role of roles)await change(document.querySelector(`#task-model-${role}`),newId);
      await click('移除此模型');
      await app.act(async()=>{app.setPage(saveButton==='保存自动摘要设置'?'summary':'models');});
      await click(saveButton);
      assert.equal(saves.length,1);
      assert.equal(state.settings_version,5,'the combined request must pass catalog and API-stage validation');
      assert.equal(state.upstreams[0].models.some(model=>model.id==='old-model'),false);
      assert.equal(state.upstreams[0].models.some(model=>model.id===newId),true);
      for(const role of roles)assert.equal(state.assignments[role],newId,role);
      assert.equal(state.assignments.embedding,'embedding');assert.equal(state.assignments.reranker,'reranker');
      assert.equal('api_key' in saves[0].upstreams[0],false,'blank secret input preserves the stored credential');
      // A later summary save must use the receipt version and retain the saved choices.
      await app.act(async()=>{app.setPage('summary');});await click('保存自动摘要设置');
      assert.equal(state.settings_version,6);
      for(const role of eventTasks)assert.equal(state.assignments[role],newId);
    },replacementState());
  });
}


test('saving a model preserves its optional reranker endpoint',async()=>{
  const base='https://synthetic.invalid/compatible-api/v1';
  await withModelSettings(async({saves,field,type,click})=>{
    const label='Reranker 完整地址';
    const endpoint=base+'/reranks';
    await type(label,endpoint);
    await click('保存上游与模型');
    assert.equal(saves.at(-1).upstreams[0].models[0].reranker_endpoint,endpoint);
    assert.equal(field(label).value,endpoint);
    await type(label,'');
    await click('保存上游与模型');
    assert.equal(saves.at(-1).upstreams[0].models[0].reranker_endpoint,'');
  },{upstreams:[{id:'u',name:'Synthetic',base_url:base,protocol:'openai',
    models:[{id:'r',upstream_model:'qwen3-rerank'}]}],assignments:{reranker:'r'}});
});


test('per-model effort conversion saves through the model form and retains the receipt',async()=>{
  await withModelSettings(async({app,saves,field,click})=>{
    const label='reasoning_effort 转换';
    assert.equal(field(label).value,'off');
    const change=async value=>app.act(async()=>{
      const select=field(label);select.value=value;select.dispatchEvent(new Event('change',{bubbles:true}));
    });
    await change('manual');
    await click('保存上游与模型');
    assert.equal(saves.at(-1).upstreams[0].models[0].reasoning_effort_conversion,'manual');
    assert.equal(field(label).value,'manual');
    assert.equal(saves.at(-1).upstreams[0].models[1].reasoning_effort_conversion,undefined);
    await app.act(async()=>{app.setPage('summary');});
    await app.act(async()=>{app.setPage('models');});
    assert.equal(field(label).value,'manual');
    for (const [mode,hint] of [['proportional','6553'],['adaptive','output_config.effort']]) {
      await change(mode);
      assert.ok(field(label).closest('details').textContent.includes(hint));
      await click('保存上游与模型');
      const [first,second]=saves.at(-1).upstreams[0].models;
      assert.equal(first.reasoning_effort_conversion,mode);
      assert.equal(second.reasoning_effort_conversion,undefined);
      assert.equal(field(label).value,mode);
    }
    await change('off');
    await click('保存上游与模型');
    assert.equal(saves.at(-1).upstreams[0].models[0].reasoning_effort_conversion,'off');
    assert.equal(field(label).value,'off');
  },{upstreams:[{id:'u',name:'Synthetic',base_url:'https://synthetic.invalid/v1',protocol:'anthropic',
    models:[{id:'a',upstream_model:'opaque-a'},{id:'b',upstream_model:'opaque-b'}]}]});
});

test('Jev help is separate from the opt-in switch and never sends credentials',async()=>{
  await withModelSettings(async({app,click,saves,state})=>{
    await app.act(async()=>app.setPage('configuration'));
    const toggle=document.querySelector('#choice-enabled');
    const help=document.querySelector('#choice-help');
    assert.equal(toggle.checked,false);
    assert.equal(help.tagName,'DIALOG');
    help.showModal=()=>{help.open=true;};
    help.close=()=>{help.open=false;};
    assert.equal(help.open,false);
    await click('了解 Jev 辅助判断');
    assert.equal(help.open,true);
    assert.equal(help.querySelector('footer a').href,'https://typesafe.ai/');
    assert.equal(help.querySelectorAll('li').length,3);
    assert.match(help.textContent,/5 美元免费额度/);
    await app.act(async()=>help.querySelector('footer button').click());
    assert.equal(help.open,false);
    assert.equal(saves.length,0);
    await app.act(async()=>toggle.click());
    assert.equal(toggle.checked,true);
    await app.act(async()=>toggle.click());
    assert.equal(state.recall.choice_enabled,false);
    assert.equal(document.querySelector('[aria-label="多卷召回"]'),null);
    assert.deepEqual(saves,[{expected_version:4,recall:{choice_enabled:true}},{expected_version:5,recall:{choice_enabled:false}}]);
  });
});
