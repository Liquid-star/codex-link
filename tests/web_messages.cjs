/* Real chat renderer: contiguous reply loading, viewport demand and cancellation. */
'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
class Element{
  constructor(tag='div'){this.tagName=tag;this.childNodes=[];this.value='';this.style={};this.dataset={};this.isConnected=true;this.rect={top:0,bottom:20};const names=new Set();this.classList={add:v=>names.add(v),remove:v=>names.delete(v),contains:v=>names.has(v),toggle(){}};}
  append(...items){this.childNodes.push(...items)} replaceChildren(...items){this.childNodes=items} addEventListener(){} setAttribute(){} querySelectorAll(){return []} focus(){} remove(){this.isConnected=false} getBoundingClientRect(){return this.rect}
}
const elements=new Map(),frames=[],timers=new Map();let timerId=0;
const document={hidden:false,getElementById(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id)},createElement:tag=>new Element(tag),createTextNode:text=>({textContent:text}),createDocumentFragment:()=>new Element(),addEventListener(){}};
const context=vm.createContext({document,console,URL,innerWidth:412,location:{origin:'http://127.0.0.1:1234'},navigator:{},window:{addEventListener(){}},crypto:require('node:crypto').webcrypto,TextEncoder,AbortController,Date,
  fetch:async()=>{throw Error('Unexpected fetch')},EventSource:class{close(){}},requestAnimationFrame:callback=>frames.push(callback),
  setTimeout:(callback,delay)=>{const id=++timerId;timers.set(id,{callback,delay});return id},clearTimeout:id=>timers.delete(id),localStorage:{getItem(){return null},setItem(){},removeItem(){}}});
let source=fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8');source=source.slice(0,source.lastIndexOf('\n(async()=>'));vm.runInContext(source,context);const run=code=>vm.runInContext(code,context);
const flat=e=>[e,...(e.childNodes||[]).flatMap(flat)],text=e=>flat(e).map(n=>n.textContent||'').join('');
const flush=async()=>{while(frames.length)frames.shift()();await new Promise(setImmediate)};
const makeReader=(prefix='开头')=>{context.replyPrefix=prefix;run('stopMessageReads();state.retired=false;state.threadId="thread";state.session={instance:"gateway"};state.view={epoch:"epoch"}');frames.length=0;const element=run('renderItem({id:"reply",type:"agentMessage",text:replyPrefix,body:{version:"v",offset:replyPrefix.length,next:"cursor-1"}})');return {element,reader:run('[...state.messageReads.values()][0]')};};
run('$("conversation").rect={top:0,bottom:800}');let passed=0;
(async()=>{
  context.normal='完整回复'.repeat(909)+'结束';const normal=run('renderItem({type:"agentMessage",text:normal})');
  assert.equal(context.normal.length,3638);assert.ok(text(normal).includes(context.normal));assert.ok(!text(normal).includes('展开全文'));assert.equal(run('state.messageReads.size'),0);passed++;
  let {element,reader}=makeReader(),calls=0;
  context.testApi=async()=>{calls++;return {text:calls===1?'中间':'结束',offset:calls===1?4:6,version:'v',next:calls===1?'cursor-2':null}};run('api=testApi');
  reader.status.rect={top:5000,bottom:5020};run('queueMessageReads()');await flush();assert.equal(calls,0);passed++;
  reader.status.rect={top:100,bottom:120};run('queueMessageReads()');await flush();await flush();await flush();
  assert.equal(calls,2);assert.ok(text(element).includes('开头中间结束'));assert.equal(run('state.messageReads.size'),0);assert.ok(!text(element).includes('后续片段'));passed++;
  // Retry the same read cursor; never append a failed response or duplicate text.
  ({element,reader}=makeReader());let seen=[];context.testApi=async url=>{seen.push(url);if(seen.length===1)throw Error('offline');return {text:'剩余全文',offset:6,version:'v',next:null}};run('api=testApi');
  await run('loadMessageRead([...state.messageReads.values()][0])');assert.ok(text(element).includes('读取暂时中断'));assert.equal(reader.text,'开头');
  reader.retry.onclick();await flush();await flush();assert.equal(seen.length,2);assert.equal(seen[0],seen[1]);assert.ok(text(element).includes('开头剩余全文'));passed++;
  // A late response from a former conversation cannot touch the current DOM.
  ({element,reader}=makeReader());let resolveRead;context.testApi=()=>new Promise(resolve=>{resolveRead=resolve});run('api=testApi');
  const pending=run('loadMessageRead([...state.messageReads.values()][0])');run('state.threadId="other";stopMessageReads()');resolveRead({text:'不应显示',offset:6,version:'v',next:null});await pending;
  assert.equal(reader.controller.signal.aborted,true);assert.equal(reader.text,'开头');assert.ok(!text(element).includes('不应显示'));passed++;
  // Owner/revision fencing also applies when a request finishes after replacement.
  ({element,reader}=makeReader());const oldOwner=run('loadMessageRead([...state.messageReads.values()][0])');run('state.view={epoch:"new-owner"}');resolveRead({text:'旧所有者',offset:6,version:'v',next:null});await oldOwner;assert.equal(reader.text,'开头');passed++;
  ({element,reader}=makeReader());context.testApi=async()=>({text:'错版本',offset:6,version:'different',next:null});run('api=testApi');await run('loadMessageRead([...state.messageReads.values()][0])');assert.equal(reader.text,'开头');passed++;
  // Live edits request fresh state instead of concatenating two reply revisions.
  ({element,reader}=makeReader());context.testApi=async()=>{const error=Error('reply changed');error.code='message_changed';throw error};run('api=testApi');await run('loadMessageRead([...state.messageReads.values()][0])');assert.equal(reader.blocked,true);assert.equal(reader.needsRefresh,true);assert.equal(reader.text,'开头');assert.ok(run('state.refreshTimer'));passed++;
  // Hidden or detached pages do not consume another body page.
  ({element,reader}=makeReader());calls=0;context.testApi=async()=>{calls++;return {text:'结束',offset:4,version:'v',next:null}};run('api=testApi');document.hidden=true;await run('loadMessageRead([...state.messageReads.values()][0])');assert.equal(calls,0);document.hidden=false;element.isConnected=false;run('queueMessageReads()');await flush();assert.equal(calls,0);passed++;
  // A code block crossing the wire boundary is rendered as one complete block.
  const prefix='```python\nprint("开';({element,reader}=makeReader(prefix));
  context.testApi=async()=>({text:'头")\n```\n\n末尾结论',offset:prefix.length+15,version:'v',next:null});run('api=testApi');await run('loadMessageRead([...state.messageReads.values()][0])');
  const code=flat(element).filter(n=>n.tagName==='code');assert.equal(code.length,1);assert.equal(code[0].textContent,'print("开头")');assert.ok(text(element).includes('末尾结论'));passed++;
  let opened;
  context.openSource=id=>{opened=id};
  run('state.threads=[{id:"source"}];selectThread=openSource');
  const sent = run('renderItem({type:"userMessage", delegation:{sourceThreadId:"source"},' +
    'content:[{type:"text",text:"**从源会话转来的正文**"}],body:{version:"v",offset:25,next:"delegated"}})');
  const label = flat(sent).find(n=>n.textContent==='由 ChatGPT 从另一个聊天发送');
  assert.equal(label.tagName,'button');
  label.onclick();
  assert.equal(opened,'source');
  context.testApi=async()=>({text:'\n\n继续阅读正文',offset:50,version:'v',next:null});run('api=testApi');
  await run('loadMessageRead([...state.messageReads.values()][0])');
  assert.ok(text(sent).includes('从源会话转来的正文'));
  assert.ok(text(sent).includes('继续阅读正文'));
  assert.ok(!text(sent).includes('展开全文'));
  const cold = run('renderItem({type:"userMessage",delegation:{sourceThreadId:"foreign",partial:true},' +
    'content:[{type:"text",text:"<script>示例</script>"}]})');
  assert.equal(flat(cold).find(n=>n.textContent==='由 ChatGPT 从另一个聊天发送').tagName,'span');
  assert.ok(text(cold).includes('历史记录只提供了部分正文'));
  assert.ok(text(cold).includes('<script>示例</script>'));
  assert.equal(flat(cold).some(n=>n.tagName==='script'),false);passed++;
  console.log(JSON.stringify({passed,scope:'complete replies, visible-only continuation with cancellation, labeled cross-chat prompts and registered source links'}));
})().catch(error=>{console.error(error);process.exitCode=1});
