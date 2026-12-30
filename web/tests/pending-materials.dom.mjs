import assert from 'node:assert/strict';
import {test,after} from 'node:test';
import {mkdtemp,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join,resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {createRequire} from 'node:module';
const webRoot=resolve(process.cwd()),require=createRequire(join(webRoot,'package.json'));
const {build,stop}=require('esbuild'),{JSDOM}=require('jsdom');
const dom=new JSDOM('<div id="root"></div>',{url:'https://synthetic.invalid'});
for(const key of ['window','document','navigator','HTMLElement','Event','Node'])Object.defineProperty(globalThis,key,{value:dom.window[key],configurable:true});
globalThis.IS_REACT_ACT_ENVIRONMENT=true;
const channels=[],NativeChannel=globalThis.MessageChannel;
globalThis.MessageChannel=class extends NativeChannel{constructor(){super();channels.push(this);}};
const directory=await mkdtemp(join(tmpdir(),'serein-pending-dom-'));
const output=await build({stdin:{contents:`import React,{act} from 'react';import {createRoot} from 'react-dom/client';import {PendingMaterials} from './src/components/PendingMaterials.jsx';export {act};export function mount(work){const root=createRoot(document.getElementById('root'));root.render(<PendingMaterials work={work}/>);return root;}`,resolveDir:webRoot,loader:'jsx'},jsx:'automatic',bundle:true,platform:'node',format:'esm',write:false,define:{'process.env.NODE_ENV':'"development"'}});
const path=join(directory,'bundle.mjs');await writeFile(path,output.outputFiles[0].text);
const {act,mount}=await import(pathToFileURL(path));let root,busy=false,skipped=false;const requests=[];
let resolution,ignoreUnits;
const item={id:17,batch_id:'synthetic',status:'open',kind:'writing',reason:'Synthetic writer failure',summary:'Book club',originals:2,original_chars:100,can_skip:true,
  locator:{source:'synthetic',session_id:'book-chat',first_at:'2025-01-01T00:00:00Z',last_at:'2025-01-01T00:01:00Z',first_raw_id:101,last_raw_id:102,preview:'FIRST_SNIPPET',longest_message:{id:102,role:'assistant',chars:2000}},
  resolved_event_ids:[],last_attempt:{role:'event_writer:0:0',error:'Synthetic error',output_chars:20}};
let deferred=false;
globalThis.fetch=async(url,options={})=>{
  requests.push({url,body:options.body?JSON.parse(options.body):null});let result;
  if(url.endsWith('/pending/17'))result={id:17,batch_id:'synthetic',resolution,messages:[{id:101,role:'user',content:'SYNTHETIC_ORIGINAL'},
    {id:102,role:'assistant',content:'L'.repeat(2000)}],last_attempt:{id:2,output_text:'SYNTHETIC_LATEST_OUTPUT'},
    last_error:{id:1,error:'Synthetic earlier error',output_text:'SYNTHETIC_BAD_OUTPUT'}};
  else if(url.endsWith('/resume-pending'))result={status:busy?'busy':'resumed',ignored_originals:2,remaining_originals:2};
  else if(url.endsWith('/resolve-pending'))result={status:'resolved'};
  else if(url.endsWith('/next'))result={status:'queued'};
  else if(url.endsWith('/status'))result={pending_materials:[{...item,status:skipped?'resolved_skipped':'resolved',resolved_event_ids:skipped?[]:['event-synthetic']}]};
  else if(url.endsWith('/recovery-preview'))result={...(deferred?{deferred_revision:'checked'}:{}),pending_id:17,batch_id:'synthetic',originals:2,original_chars:100,max_input_chars:5000,batches:2,oversized_batches:0,can_rebatch:true};
  else if(url.endsWith('/rebatch'))result={status:'rebatched'};
  else if(url.endsWith('/skip-batch')){skipped=true;result={status:'skipped_batch',skipped_originals:2};}
  else throw new Error('Unexpected request '+url);
  if(ignoreUnits&&result.messages){
    result.ignore_units=ignoreUnits;
    result.messages.push({id:103,role:'user',content:'内部检查'},{id:104,role:'assistant',content:'[PASS]'});
  }
  return {ok:true,json:async()=>structuredClone(result)};
};
const button=text=>[...document.querySelectorAll('button')].find(node=>(node.getAttribute("aria-label")||node.textContent)===text);
async function render(status,attempts=[],pending=item){if(root)await act(async()=>root.unmount());requests.length=0;skipped=false;await act(async()=>{root=mount({status,attempts,pending_materials:[pending]});});}
async function click(text){await act(async()=>{button(text).click();});}
after(async()=>{if(root)await act(async()=>root.unmount());dom.window.close();stop();for(const c of channels){c.port1.close();c.port2.close();}globalThis.MessageChannel=NativeChannel;await rm(directory,{recursive:true,force:true});});

test('an isolated child keeps explicit replanning scoped to its pending id',async()=>{
  await render(undefined,[],{...item,batch_id:'pipeline:group:synthetic-child',resume_requires_replan:true,
    reason:'Independent sibling already saved; this group remains retained'});
  const replan=[...document.querySelectorAll('button')].find(node=>(node.getAttribute("aria-label")||node.textContent).includes('\u91cd\u65b0\u5207\u5206'));
  assert(replan&&!replan.disabled);
  await act(async()=>{replan.click();});
  assert.deepEqual(requests.find(row=>row.url.endsWith('/resume-pending')).body,{pending_id:17,replan:true});
  assert(requests.findIndex(row=>row.url.endsWith('/resume-pending'))<requests.findIndex(row=>row.url.endsWith('/next')));
  assert(!requests.some(row=>row.body?.batch_id==='pipeline:isolated-parent'));
});
test('pending summaries do not fetch originals until explicitly opened',async()=>{
  await render();assert.match(document.body.textContent,/已切分待补写/);assert(!requests.length);
  assert.match(document.body.textContent,/book-chat/);assert.match(document.body.textContent,/raw:101/);assert.match(document.body.textContent,/FIRST_SNIPPET/);
  assert(!document.body.textContent.includes('SYNTHETIC_ORIGINAL'));
  await click('查看原话与最后输出');assert.match(document.body.textContent,/SYNTHETIC_ORIGINAL/);
  const detail=document.querySelector('.pending-material-detail');
  assert.equal(detail.querySelector('.pending-output').textContent,'SYNTHETIC_LATEST_OUTPUT');
  const previous=[...detail.querySelectorAll('details')].find(node=>node.querySelector('summary')?.textContent==='查看上一次错误');
  assert(!previous.open);assert.match(previous.textContent,/SYNTHETIC_BAD_OUTPUT/);
  assert.equal(document.querySelectorAll('.pending-originals article').length,2);
  assert(!button('确认结清这份待办'));
  assert.equal(document.querySelector('.pending-originals article pre').textContent,'SYNTHETIC_ORIGINAL');
});
test('verified disposition needs confirmation and refreshes without scheduling another run',async()=>{
  resolution={settled:1,skipped:1,manual_skip:0,revision:'checked'};
  try{
    await render('running');await click('查看原话与最后输出');
    assert(button('确认结清这份待办').disabled);
    await render('idle');await click('查看原话与最后输出');
    assert.match(document.body.textContent,/已关联 Event 1 条，自动跳过 1 条，手动跳过 0 条/);
    assert.equal(requests.length,1);
    await click('确认结清这份待办');
    assert.deepEqual(requests.slice(1),[
      {url:'/__serein/pipeline/resolve-pending',body:{pending_id:17,revision:'checked',confirm:'RESOLVE_PROCESSED_PENDING'}},
      {url:'/__serein/pipeline/status',body:null},
    ]);
    assert(!button('确认结清这份待办'));
    assert.match(document.body.textContent,/已结清待办 17/);
  }finally{resolution=undefined;}
});
test('only complete exchanges can be excluded after a local preview',async()=>{
  ignoreUnits=[[101,102],[103,104]];
  const choices=()=>[...document.querySelectorAll('.pending-exclusion input')];
  const toggle=async n=>act(async()=>{choices()[n].click();});
  try{
    await render('running');await click('查看原话与最后输出');
    assert(choices().every(node=>node.disabled));
    await render('idle');await click('查看原话与最后输出');
    assert.equal(choices().length,2);
    assert(!document.querySelector('.pending-material-detail .settings-disclosure').open);
    await toggle(1);
    assert.deepEqual([...document.querySelectorAll('.pending-excluded')].map(n=>n.dataset.rawId),['103','104']);
    assert(button('从失败步骤继续').disabled);
    await toggle(0);
    assert(button('确认忽略并继续').disabled);
    await click('清空选择');
    assert(!button('确认忽略并继续'));
    assert(!button('从失败步骤继续').disabled);
    await toggle(1);
    assert.equal(requests.length,1);
    busy=true;await click('确认忽略并继续');
    assert(!requests.some(r=>r.url.endsWith('/next')));
    assert(choices()[1].checked);
    busy=false;await click('确认忽略并继续');
    assert.deepEqual(requests.slice(-3),[
      {url:'/__serein/pipeline/resume-pending',body:{pending_id:17,batch_id:'synthetic',ignore_source_ids:[103,104],confirm:'IGNORE_PIPELINE_ORIGINALS'}},
      {url:'/__serein/pipeline/next',body:{include_recent:true}},
      {url:'/__serein/pipeline/status',body:null}
    ]);
    assert.match(document.body.textContent,/已忽略 2 条原话，剩余 2 条重新整理/);
  }finally{busy=false;ignoreUnits=undefined;}
});

test('continuing a pending item sends its id and starts work only after resume',async()=>{
  await render();await click('从失败步骤继续');assert.deepEqual(requests[0].body,{pending_id:17,replan:false});assert(requests.some(r=>r.url.endsWith('/next')));assert.match(document.body.textContent,/event-synthetic/);
});
test('settlement explains which originals were held and whether Writer participated',async()=>{
  await render('completed',[],{...item,settlement:{writer_stage:'not_started',
    reasons:[{source_ids:[101,102],reason:'目前有 1 轮完整交流，设置要求至少 2 轮。'}]}});
  assert.match(document.body.textContent,/本批未进入 Writer 写作/);
  assert.match(document.body.textContent,/#101、#102.*1 轮完整交流/);
  await render('completed',[],{...item,settlement:{writer_stage:'returned',reasons:[]}});
  assert.match(document.body.textContent,/本批已收到 Writer 返回/);
  assert.match(document.body.textContent,/旧记录没有单列/);
  await render('completed',[],{...item,reason:'本轮尚有 10 条原话未结算；同批已保存 1 条事件',
    settlement:{writer_stage:'requested',reasons:[{source_ids:Array.from({length:10},(_,i)=>i+1),reason:'待核对'}]}});
  assert.match(document.body.textContent,/本批已创建 Writer 任务.*同批已保存 1 条事件/);
  const sources=document.querySelector('.pending-material__reason details');
  assert.equal(sources.open,false);
  assert.match(sources.textContent,/10 条原话.*#9、#10/);
  assert.equal(requests.length,0);
});
test('a busy pipeline does not start another task',async()=>{
  await render();busy=true;await click('从失败步骤继续');busy=false;assert(!requests.some(r=>r.url.endsWith('/next')));assert.match(document.body.textContent,/整理正在运行/);
});

test('a fully deferred cut offers inspection and explicit replanning',async()=>{
  await render('idle',[],{...item,resume_requires_replan:true});
  assert.match(document.querySelector('.pending-material [role=status]').textContent,/本批原话全部暂缓/);
  assert(!button('继续整理这批材料')&&!button('从失败步骤继续'));
  assert(!button('查看原话与最后输出').disabled);
  await click('重新切分，保留归线');
  assert.deepEqual(requests[0].body,{pending_id:17,replan:true});
});
test('smaller batches require preview and an explicit confirmation',async()=>{
  await render();await click('按更小材料重新整理');assert(!requests.some(r=>r.url.endsWith('/rebatch')));await click('确认拆小并整理');assert.deepEqual(requests.find(r=>r.url.endsWith('/rebatch')).body,{batch_id:'synthetic',max_input_chars:5000,confirm:'REBATCH_PIPELINE_BATCH'});
});

test('locating the longest original opens its complete text and focuses the correct message',async()=>{
  await render();await click('定位这条原话');
  assert.equal(document.activeElement.dataset.rawId,'102');
  const message=document.querySelector('[data-raw-id="102"]');
  assert.equal(message.querySelector('details').open,true);
  assert.equal(message.querySelector('pre').textContent.length,2000);
});

test('attempt history shows the recorded model and prompt and opens only its own batch',async()=>{
  const attempt={id:42,batch_id:'synthetic',role:'track_router:0',model:'previous-model',prompt_chars:90000,
    attempt:1,output_chars:0,error:'Upstream returned HTTP 400'};
  await render('completed',[attempt]);
  const history=document.querySelector('summary').parentElement;
  history.open=true;
  assert.match(history.textContent,/上游拒绝了归线请求/);
  assert.match(history.textContent,/previous-model/);
  assert(history.textContent.includes((90000).toLocaleString()));
  assert.match(history.textContent,/本批 2 条原话/);
  assert.equal(requests.length,0);
  await click('查看最长原话');
  assert.equal(document.activeElement.dataset.rawId,'102');
  await render('completed',[{...attempt,batch_id:'other',model:null,prompt_chars:null}]);
  assert.equal(button('查看最长原话'),undefined);
  assert(!document.querySelector('summary').parentElement.textContent.includes('请求提示词'));
});

test('skipping is limited to the selected batch and requires a preview plus confirmation',async()=>{
  await render();await click('跳过本批，保留原话');
  assert(!requests.some(r=>r.url.endsWith('/skip-batch')));
  await click('取消');assert(!requests.some(r=>r.url.endsWith('/skip-batch')));
  await click('跳过本批，保留原话');await click('确认仅跳过本批');
  assert.deepEqual(requests.find(r=>r.url.endsWith('/skip-batch')).body,{batch_id:'synthetic',confirm:'SKIP_PIPELINE_BATCH'});
  assert.match(document.body.textContent,/已手动跳过，原话保留/);
});

test('a running task still permits material inspection while preventing competing recovery actions',async()=>{
  await render('running');
  assert.match(document.querySelector('.pending-material [role=status]').textContent,/后台正在整理/);
  for(const label of ['从失败步骤继续','重新切分，保留归线','按更小材料重新整理','跳过本批，保留原话'])assert.equal(button(label).disabled,true);
  await click('查看原话与最后输出');assert.equal(requests.length,1);
});

test('queued and individually running materials explain the lock beside their recovery controls',async()=>{
  for(const [status,itemStatus,reason] of [['queued','open','后台整理已排队'],['idle','running','本批已在处理中']]){
    await render(status,[],{...item,status:itemStatus});
    assert(document.querySelector('.pending-material [role=status]').textContent.includes(reason));
    assert(button('从失败步骤继续').disabled);
    await click('从失败步骤继续');
    assert.equal(requests.length,0);
    assert(!button('查看原话与最后输出').disabled);
  }
});

test('a deferred batch can continue and gives immediate feedback while the request is pending',async()=>{
  await render('idle',[],{...item,last_attempt:{role:'event_curator',output_chars:950}});
  const cardStatus=()=>document.querySelector('.pending-material [role=status]').textContent;
  assert.match(cardStatus(),/可以继续/);
  assert(!button('从失败步骤继续'));
  let finish;
  const originalFetch=globalThis.fetch;
  let deferred=false;
globalThis.fetch=async(...args)=>{
    if(args[0].endsWith('/resume-pending'))await new Promise(resolve=>{finish=resolve;});
    return originalFetch(...args);
  };
  try{
    await click('继续整理这批材料');
    assert.match(cardStatus(),/正在处理刚才的操作/);
    assert(button('继续整理这批材料').disabled);
    assert(!button('查看原话与最后输出').disabled);
  }finally{
    await act(async()=>finish?.());
    globalThis.fetch=originalFetch;
  }
  assert.deepEqual(requests[0].body,{pending_id:17,replan:false});
  assert.match(document.body.textContent,/event-synthetic/);
});

test('one deferred exchange can be skipped without launching the next task',async()=>{
  deferred=true;
  try{
    await render('idle',[],{...item,batch_status:'done',resume_requires_replan:true,last_attempt:null});
    await click('跳过本批，保留原话');
    assert.match(document.body.textContent,/不会调用模型/);
    await click('取消');
    assert(!requests.some(r=>r.url.endsWith('/skip-batch')));
    await click('跳过本批，保留原话');await click('确认仅跳过本批');
    assert.deepEqual(requests.map(r=>r.url.split('/').pop()),['recovery-preview','recovery-preview','skip-batch','status']);
    assert.deepEqual(requests[2].body,{batch_id:'synthetic',confirm:'SKIP_PIPELINE_BATCH',deferred_revision:'checked'});
    assert(!button('跳过本批，保留原话'));
  }finally{deferred=false;}
});

test('a stale deferred row cannot confirm an ordinary skip',async()=>{
  await render('idle',[],{...item,batch_status:'done',resume_requires_replan:true});
  await click('跳过本批，保留原话');
  assert.match(document.body.textContent,/待办状态已变化/);
  assert(!button('确认仅跳过本批'));
});
