/* Behavioral checks for the composer and untrusted Markdown, without a browser. */
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
class Element{
  constructor(tag='div'){this.tagName=tag;this.childNodes=[];this.events={};this.value='';this.style={};this.classList={toggle(){},contains(){return true},add(){},remove(){}};this.scrollHeight=20;this.clientHeight=100;this.dataset={};}
  append(...items){this.childNodes.push(...items)}
  replaceChildren(...items){this.childNodes=items}
  addEventListener(name,callback){this.events[name]=callback}
  setAttribute(name,value){this[name]=value}
  querySelectorAll(){return []}
  focus(){}
}
const elements=new Map();const timers=[];const storage=new Map();
const document={getElementById(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id)},
  createElement:tag=>new Element(tag),createTextNode:text=>({textContent:text}),createDocumentFragment:()=>new Element('fragment'),addEventListener(){}};
const context=vm.createContext({document,console,URL,innerWidth:412,location:{origin:'http://127.0.0.1:12345'},
  crypto:require('node:crypto').webcrypto,window:{addEventListener(){}},navigator:{},
  setTimeout:(callback)=>{timers.push(callback);return timers.length},clearTimeout(){},requestAnimationFrame:callback=>callback(),
  AbortController,TextEncoder,fetch:async()=>{throw Error('fixture offline')},EventSource:class{close(){}},
  localStorage:{get length(){return storage.size},key:index=>Array.from(storage.keys())[index],getItem:key=>storage.get(key)||null,setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)}});
vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8'),context);
const run=source=>vm.runInContext(source,context,{timeout:1000});
let passed=0;const check=(name,callback)=>{callback();passed++;};
check('IME composition Enter cannot send',()=>{
  run('sendMessage=()=>{window.sent=(window.sent||0)+1}');
  const message=document.getElementById('message');message.events.compositionstart();
  message.events.keydown({key:'Enter',isComposing:false,preventDefault(){throw Error('IME was intercepted')}});
  assert.equal(context.window.sent,undefined);
});
check('IME commit event before keydown is guarded',()=>{
  document.getElementById('message').events.compositionend();
  document.getElementById('message').events.keydown({key:'Enter',isComposing:false,preventDefault(){throw Error('commit was intercepted')}});
  assert.equal(context.window.sent,undefined);
});
check('legacy keyCode229 is guarded',()=>{
  document.getElementById('message').events.keyup({key:'Enter'});
  document.getElementById('message').events.keydown({key:'Enter',keyCode:229,isComposing:false,preventDefault(){throw Error('legacy IME was intercepted')}});
  assert.equal(context.window.sent,undefined);
});
check('ordinary Enter sends once and Shift Enter preserves newline',()=>{
  let prevented=0;const callback=document.getElementById('message').events.keydown;
  callback({key:'Enter',isComposing:false,preventDefault(){prevented++}});
  callback({key:'Enter',shiftKey:true,isComposing:false,preventDefault(){throw Error('newline intercepted')}});
  assert.equal(context.window.sent,1);assert.equal(prevented,1);
});
check('malformed code fences always make parser progress',()=>{
  const result=run('markdown("```python```\\nnext line")');assert.ok(result.childNodes.length);
});
function flatten(element){return [element,...(element.childNodes||[]).flatMap(flatten)]}
check('a diagram is eligible after its closing fence, preserving copy and following text',()=>{
  let attached;
  context.window.CodexFlowchart={attach(block,heading,pre,value){attached=value}};
  const fence=String.fromCharCode(96).repeat(3);
  const source='flowchart TD\nA[开始] --> B[完成]';
  const partial=fence+'mermaid\n'+source;
  run('markdown('+JSON.stringify(partial)+')');
  assert.equal(attached,undefined);
  const result=flatten(run('markdown('+JSON.stringify(partial+'\n'+fence+'\n\n流程图之后的段落')+')'));
  assert.equal(attached,source);
  assert.ok(result.some(value=>value.tagName==='code'&&value.textContent===source));
  assert.ok(result.some(value=>value.textContent==='流程图之后的段落'));
  delete context.window.CodexFlowchart;
});
check('raw HTML remains text',()=>{
  const result=flatten(run('markdown("<img src=x onerror=alert(1)>")'));
  assert.ok(!result.some(value=>value.tagName==='img'));
  assert.ok(result.some(value=>value.textContent?.includes('<img')));
});
check('javascript links are inert',()=>{
  const result=flatten(run('markdown("[link](javascript:alert(1))")'));
  assert.ok(!result.some(value=>value.href?.startsWith('javascript:')));
});
check('remote images do not make third party requests',()=>{
  const result=flatten(run('markdown("![private](https://evil.invalid/pixel.png)")'));
  assert.ok(!result.some(value=>value.tagName==='img'));
});
check('draft import rejects different machine identity',()=>{
  run('state.host={id:"computer-a"}');
  assert.equal(run('window.codexImportDrafts({hostId:"computer-b",drafts:{"codex-link:computer-b:x":"secret"}})'),false);
  assert.equal(storage.size,0);
});
check('uncertain delivery disables further mutation',()=>{
  run('state.initializing=false;state.snapshot={live:true};state.uncertain={sent:{actionId:"test"}};state.busy=false;updateComposer()');
  assert.equal(document.getElementById('send').disabled,true);
});
(async()=>{
  await run('rememberAction({actionId:"11111111-1111-4111-8111-111111111111",kind:"answer",threadId:"thread",answers:{secret:["never persist this"]}})');
  const saved=storage.get('codex-link:computer-a:pending-action');assert.ok(saved&&!saved.includes('never persist'));passed++;
  run('state.uncertain=null;restorePendingAction()');assert.equal(run('state.uncertain.sent.actionId'),'11111111-1111-4111-8111-111111111111');passed++;
  const exported=run('window.codexExportDrafts()');assert.ok(exported.drafts['codex-link:computer-a:pending-action']);assert.equal(run('state.retired'),true);passed++;
  console.log(JSON.stringify({passed,scope:'composer IME, safe Markdown, private drafts, durable uncertain delivery without secret answers'}));
})().catch(error=>{console.error(error);process.exitCode=1});
