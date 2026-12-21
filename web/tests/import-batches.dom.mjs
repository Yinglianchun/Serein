import assert from 'node:assert/strict';
import {mkdtemp,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join,resolve,sep} from 'node:path';
import {pathToFileURL} from 'node:url';
import {build} from 'esbuild';
import {JSDOM} from 'jsdom';

const dom=new JSDOM('<div id="root"></div>',{url:'http://synthetic.invalid',pretendToBeVisual:true});
for(const key of ['window','document','navigator','HTMLElement','Event','Node'])
  Object.defineProperty(globalThis,key,{value:dom.window[key],configurable:true});
globalThis.IS_REACT_ACT_ENVIRONMENT=true;
dom.window.requestAnimationFrame=callback=>setTimeout(callback,0);
let poll,root,historyReads=0,statusScrolls=0;
dom.window.HTMLElement.prototype.scrollIntoView=function(){assert.equal(this.getAttribute('role'),'status');statusScrolls++;};
const interval=globalThis.setInterval,clear=globalThis.clearInterval;
globalThis.setInterval=fn=>{poll=fn;return 1;};globalThis.clearInterval=()=>{};
const job={id:'synthetic-upload',filename:'Synthetic history.json',format:'messages',sessions:1,total:1000,
  status:'ready',processed:0,inserted:0,duplicate:0,failed:0,errors:[],warnings:[],preview:[],event_boundary_active:true};
const requests=[],previewRequests=[];
globalThis.fetch=async(url,options={})=>{
  let data;
  if(url==='/__serein/imports'){historyReads++;data={items:[job],tagging:{}};}
  else if(url==='/__serein/imports/preview'){
    const args=JSON.parse(options.body);previewRequests.push(args);
    data={...job,id:'synthetic-preview',filename:args.filename,status:'ready',task:null};
    if(args.filename==='conversation.md')Object.assign(data,{format:'aru',total:2,preview:[{role:'user',text:'第一条'},{role:'assistant',text:'第二条'}]});
  }
  else if(url.endsWith('/continue')){
    const args=JSON.parse(options.body);requests.push(args);
    job.task={status:'queued',arguments:args};data=job.task;
  }else if(url.endsWith('/pause')){
    job.task.status='paused';data=job.task;
  }else if(url.endsWith('/skip-summary')){
    job.summary_choice='skip';data={status:'skipped',originals:job.inserted};
  }else if(url.endsWith('/summarize')){
    data={released:job.event_boundary_active,originals:job.inserted,task:{status:job.event_boundary_active?'queued':'running'}};
    job.event_boundary_active=false;job.summary_choice=null;
  }else throw new Error('Unexpected request '+url);
  return {ok:true,json:async()=>structuredClone(data)};
};
const directory=await mkdtemp(join(tmpdir(),'serein-import-dom-'));
try{
  const output=await build({stdin:{contents:`import React,{act} from 'react';import {createRoot} from 'react-dom/client';import {ConversationImport} from './src/components/ConversationImport.jsx';export {act};export function show(root,active){root.render(<ConversationImport active={active}/>);}export function mount(active=true){const root=createRoot(document.getElementById('root'));show(root,active);return root;}`,resolveDir:process.cwd(),loader:'jsx'},jsx:'automatic',bundle:true,platform:'node',format:'esm',write:false,define:{'process.env.NODE_ENV':'"development"'}});
  const path=join(directory,'bundle.mjs');await writeFile(path,output.outputFiles[0].text);
  const {act,mount,show}=await import(pathToFileURL(path));
  const wait=()=>new Promise(resolve=>setTimeout(resolve,20));
  const button=text=>[...document.querySelectorAll('button')].find(node=>(node.getAttribute("aria-label")||node.textContent)===text);
  const toggle=()=>[...document.querySelectorAll('label')].find(node=>node.textContent.includes('大批量导入')).querySelector('input');
  await act(async()=>{root=mount(false);await wait();});
  assert.equal(historyReads,0,'Inactive settings tab does not read import history');
  assert.equal(poll,undefined);
  await act(async()=>{show(root,true);await wait();});
  assert.equal(historyReads,1);
  Object.defineProperty(document,'hidden',{value:true,configurable:true});
  await act(async()=>{await poll();});
  assert.equal(historyReads,1,'Hidden browser tab skips scheduled reads');
  delete document.hidden;
  assert.equal(toggle().checked,false,'Large batches are opt-in');
  await act(async()=>{toggle().click();});
  await act(async()=>{button('开始导入').click();await wait();});
  assert.deepEqual(requests,[{large_batch:true}]);
  assert(toggle().disabled);assert(button('开始导入').disabled);
  job.task={...job.task,status:'running',entries_per_second:25,remaining:925,eta_seconds:37};
  Object.assign(job,{processed:75,inserted:75,status:'paused'});
  await act(async()=>{await poll();});
  assert.match(document.body.textContent,/剩余 925 条.*预计还需/);
  await act(async()=>{button('暂停').click();await wait();});
  assert.equal(toggle().disabled,false);assert.equal(toggle().checked,true);
  assert.doesNotMatch(document.body.textContent,/预计还需/);
  await act(async()=>{root.unmount();root=mount();await wait();});
  assert.equal(toggle().checked,true,'Reload keeps the saved import choice');
  const input=document.querySelector('input[type="file"]'),upload=document.querySelector('.import-upload');
  const format=document.querySelector('select'),tagging=document.querySelector('input[role="switch"]');
  await act(async()=>{format.value='conversation';format.dispatchEvent(new Event('change',{bubbles:true}));tagging.click();});
  const priorPreview=document.querySelector('.import-preview').textContent;
  let reads=0;
  const database={name:'serein-backup.db',size:40_000_000,text:async()=>{reads++;throw new Error('Database must not be read');}};
  const drop=new Event('drop',{bubbles:true,cancelable:true});
  Object.defineProperty(drop,'dataTransfer',{value:{files:[database]}});
  await act(async()=>{upload.dispatchEvent(drop);await wait();});
  const recovery=()=>document.querySelector('a[href*="deployment-guide.md"]');
  assert.match(document.querySelector('[role="status"]').textContent,/\.db.*不能从聊天导入.*文件未上传.*停服.*现有数据副本/);
  assert.equal(reads,0);assert.equal(previewRequests.length,0);assert.equal(statusScrolls,1);
  assert.equal(recovery().getAttribute('href'),'https://github.com/Yinglianchun/Serein/blob/main/docs/deployment-guide.md#8-数据在哪里与如何备份');
  Object.defineProperty(input,'files',{value:[{...database,name:'BACKUP.DB',size:10}],configurable:true});
  await act(async()=>{input.dispatchEvent(new Event('change',{bubbles:true}));await wait();});
  assert(recovery(),'A .DB received through the file input also shows recovery advice');
  assert.equal(reads,0);assert.equal(previewRequests.length,0);assert.equal(input.value,'');
  assert.equal(input.accept,'.json,.jsonl,.md,.txt');
  assert.equal(format.value,'conversation');assert.equal(tagging.checked,false);
  assert.equal(document.querySelector('.import-preview').textContent,priorPreview,'Rejected backup preserves the current import');
  for(const filename of ['history.json','history.jsonl','history.md','history.txt']){
    const content='Synthetic conversation '+filename;
    Object.defineProperty(input,'files',{value:[{name:filename,size:content.length,text:async()=>content}],configurable:true});
    await act(async()=>{input.dispatchEvent(new Event('change',{bubbles:true}));await wait();});
    assert.deepEqual(previewRequests.at(-1),{filename,content,mode:'conversation',tagging:false});
    assert.equal(recovery(),null,'A normal import clears the database-only notice');
  }
  assert.equal(previewRequests.length,4);assert.equal(statusScrolls,2,'Only rejected databases scroll the existing status into view');
  let resumeRead;
  const incoming={name:'dropped.txt',size:9,text:()=>new Promise(resolve=>{reads++;resumeRead=resolve;})};
  function dropFile(file){
    const event=new Event('drop',{bubbles:true,cancelable:true});
    Object.defineProperty(event,'dataTransfer',{value:{files:[file]}});
    upload.dispatchEvent(event);
    assert(event.defaultPrevented);
  }
  await act(async()=>{dropFile({...incoming,size:32_000_001});});
  assert.equal(reads,0);
  await act(async()=>{upload.dispatchEvent(new Event('dragover',{bubbles:true,cancelable:true}));});
  assert(upload.classList.contains('is-dragging'));
  await act(async()=>{dropFile(incoming);dropFile(incoming);});
  assert.equal(reads,1);
  assert(input.disabled);
  assert(!upload.classList.contains('is-dragging'));
  await act(async()=>{resumeRead('synthetic');await wait();});
  assert.deepEqual(previewRequests.slice(4),[{filename:'dropped.txt',content:'synthetic',mode:'conversation',tagging:false}]);
  assert(!input.disabled);
  assert.match(document.getElementById('conversation-upload-help').textContent,/Aru.*单个对话.*\.md/);
  const aru='# 测试\n\n> 由 Aru 导出于: 2026-01-01T10:02:00Z\n\n---\n\n## 你 · 2026-01-01T10:00:00Z\n\n第一条\n\n## 助手 · 2026-01-01T10:01:00Z\n\n第二条';
  await act(async()=>{dropFile({name:'conversation.md',size:aru.length,text:async()=>aru});await wait();});
  assert.equal(previewRequests.at(-1).content,aru);
  assert.match(document.querySelector('.import-preview').textContent,/conversation\.md · Aru · 1 个对话 · 2 条.*用户第一条AI第二条/);
  assert.equal(requests.length,1,'Preview must not start another import');
  Object.assign(job,{status:'completed',processed:1000,inserted:1000,task:{status:'completed'}});
  await act(async()=>{root.unmount();root=mount();await wait();});
  assert.match(document.querySelector('.import-preview').textContent,/已归档/);
  const notice=()=>document.querySelector('[role="status"]').textContent;
  await act(async()=>{button('跳过这份文件，保留原话').click();await wait();});
  assert.match(notice(),/跳过/);
  job.auto_boundary_originals=75;
  await act(async()=>{button('仅整理此文件').click();await wait();});
  assert.match(notice(),/排队/);
  assert.match(document.body.textContent,/75 条原话.*启用边界.*恢复.*全库.*费用/);
  job.auto_boundary_originals=0;
  job.summary_note='此文件暂时没有稳定的对话单元，请等待完整回复。';
  await act(async()=>{await poll();});
  assert.doesNotMatch(document.body.textContent,/启用边界/);
  assert.match(document.body.textContent,/没有稳定的对话单元/);
  await act(async()=>{button('仅整理此文件').click();await wait();});
  assert.match(notice(),/正在整理/);
  console.log('PASS import DOM: opt-in, request body, running controls, ETA, pause/reload, database rejection and normal previews');
  await act(async()=>root.unmount());root=null;
}finally{
  if(root)root.unmount();dom.window.close();
  globalThis.setInterval=interval;globalThis.clearInterval=clear;
  assert(resolve(directory).startsWith(resolve(tmpdir())+sep));
  await rm(directory,{recursive:true,force:true});
}
process.exit(0);
