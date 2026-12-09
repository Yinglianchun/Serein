import assert from 'node:assert/strict';
import {test} from 'node:test';
import {mkdtemp,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {build,stop} from 'esbuild';
import {JSDOM} from 'jsdom';

test('recall simulator compares a local trial without writing settings until explicit save',async()=>{
  const dom=new JSDOM('<div id="root"></div>',{url:'https://synthetic.invalid'});
  for(const key of ['window','document','navigator','HTMLElement','HTMLInputElement','HTMLTextAreaElement','Event','CustomEvent','Node'])
    Object.defineProperty(globalThis,key,{value:dom.window[key],configurable:true});
  const nativeChannel=globalThis.MessageChannel, channels=[];
  globalThis.MessageChannel=class extends nativeChannel {constructor(){super();channels.push(this);}};
  globalThis.IS_REACT_ACT_ENVIRONMENT=true;
  HTMLElement.prototype.scrollTo=()=>{};
  const state={settings_version:4,identity:{user_name:'User',ai_name:'AI'},features:{},recall:{direct_threshold:.65}};
  const patches=[],simulations=[];
  globalThis.fetch=async(url,options={})=>{
    if(url==='/__serein/gateway/recall'){
      simulations.push(JSON.parse(options.body).direct_threshold);
      return {ok:true,json:async()=>({cards:[],debug:{}})};
    }
    assert.equal(url,'/__serein/settings');
    if(options.method==='PATCH'){
      const body=JSON.parse(options.body);patches.push(body);
      Object.assign(state.recall,body.recall);state.settings_version++;
    }
    return {ok:true,json:async()=>structuredClone(state)};
  };
  const directory=await mkdtemp(join(tmpdir(),'serein-recall-trial-'));let app,root;
  try{
    const output=await build({stdin:{contents:`import React,{act} from 'react';import {createRoot} from 'react-dom/client';
      import {BasementPage} from './src/pages/BasementPage.jsx';export {act};
      export function mount(){const root=createRoot(document.getElementById('root'));root.render(<BasementPage/>);return root;}`,
      resolveDir:fileURLToPath(new URL('..',import.meta.url)),loader:'jsx'},jsx:'automatic',loader:{'.css':'empty'},bundle:true,platform:'node',format:'esm',write:false,
      define:{'process.env.NODE_ENV':'"development"','import.meta.env.BASE_URL':'"/"'}});
    const path=join(directory,'bundle.mjs');await writeFile(path,output.outputFiles[0].text);app=await import(pathToFileURL(path));
    await app.act(async()=>{root=app.mount();});
    const trial=document.querySelector('.recall-threshold-bar input');
    assert(trial,'the trial can be entered independently from the live setting');
    await app.act(async()=>{
      for(const [field,value] of [[trial,'0.72'],[document.querySelector('#recall-simulator-query'),'合成测试']]){
        Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field),'value').set.call(field,value);
        field.dispatchEvent(new Event('input',{bubbles:true}));
      }
      trial.dispatchEvent(new window.FocusEvent('focusout',{bubbles:true}));
    });
    const click=label=>app.act(async()=>[...document.querySelectorAll('button')].find(node=>node.textContent===label).click());
    await click('运行两档对照');
    assert.deepEqual(simulations,[.65,.72]);
    assert.equal(state.recall.direct_threshold,.65);
    assert.deepEqual(patches,[]);
    await click('保存此阈值');
    assert.deepEqual(patches,[{expected_version:4,recall:{direct_threshold:.72}}]);
    assert.equal(state.recall.direct_threshold,.72);
  }finally{
    if(root)await app.act(async()=>root.unmount());
    dom.window.close();globalThis.MessageChannel=nativeChannel;
    for(const channel of channels){channel.port1.close();channel.port2.close();}
    await rm(directory,{recursive:true,force:true});await stop();
  }
});
