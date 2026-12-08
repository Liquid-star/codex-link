/* Actual app.js state machine: final SSE during GET, safe read retry and delta fencing. */
'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
class Element{
  constructor(){this.childNodes=[];this.events={};this.value='';this.style={};this.classList={toggle(){},add(){},remove(){},contains(){return false}};this.scrollHeight=0;this.scrollTop=0;this.clientHeight=100;this.dataset={};}
  get children(){return this.childNodes}
  getBoundingClientRect(){return {top:0,bottom:this.clientHeight}}
  append(...v){this.childNodes.push(...v)} replaceChildren(...v){this.childNodes=v} addEventListener(n,f){this.events[n]=f} setAttribute(){} querySelectorAll(){return []} focus(){}
}
const elements=new Map(),timers=new Map(),storage=new Map();let nextTimer=1;
const document={hidden:false,getElementById(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id)},createElement:()=>new Element(),createTextNode:text=>({textContent:text}),createDocumentFragment:()=>new Element(),addEventListener(){}};
const context=vm.createContext({document,console,URL,innerWidth:412,location:{origin:'http://127.0.0.1:1234'},navigator:{},window:{addEventListener(){}},
  crypto:require('node:crypto').webcrypto,TextEncoder,AbortController,Date,EventSource:class{close(){}},
  fetch:async()=>{const e=Error('aborted');e.name='AbortError';throw e},
  setTimeout:(callback,delay)=>{const id=nextTimer++;timers.set(id,{callback,delay});return id},clearTimeout:id=>timers.delete(id),requestAnimationFrame:callback=>callback(),
  localStorage:{get length(){return storage.size},key:i=>Array.from(storage.keys())[i],getItem:k=>storage.get(k)||null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)}});
let source=fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8');source=source.slice(0,source.lastIndexOf('\n(async()=>'));
vm.runInContext(source,context);const run=code=>vm.runInContext(code,context);
function fireRefresh(){const id=run('state.refreshTimer'),timer=timers.get(id);assert.ok(timer,'refresh was scheduled');timers.delete(id);timer.callback();}
const view=(revision='a')=>({mode:'reset',instance:'test',threadId:'thread',epoch:'epoch',revision,header:{id:'thread',live:true,requests:[]},turns:[{id:'one',items:[{type:'agentMessage',text:revision}]}]});
let passed=0;
(async()=>{
  // Keep operation and read timeout wording/semantics distinct.
  await assert.rejects(run('api("/api/view/thread")'),error=>error.code==='read_timeout'&&!error.message.includes('尚未确认'));passed++;
  await assert.rejects(run('api("/api/action",{method:"POST"})'),error=>error.code==='delivery_uncertain');passed++;
  run('state.threadId="thread";state.session={instance:"test"};state.initializing=false;drawSnapshot=()=>{window.draws=(window.draws||0)+1}');
  let reads=0,resolveFirst;
  context.testApi=()=>{reads++;return reads===1?new Promise(resolve=>{resolveFirst=resolve}):Promise.resolve(view('b'))};run('api=testApi');
  const first=run('refreshSnapshot()');run('scheduleRefresh()');fireRefresh();assert.equal(reads,1);
  resolveFirst(view('a'));await first;fireRefresh();await new Promise(setImmediate);
  assert.equal(reads,2);assert.equal(run('state.snapshot.turns[0].items[0].text'),'b');passed++;
  // A failed GET retains content/draft and never becomes an uncertain mutation.
  run('state.dirty=false;state.uncertain=null;$("message").value="保留草稿"');
  context.testApi=async()=>{throw Error('temporary read failure')};run('api=testApi');await run('refreshSnapshot()');
  assert.equal(run('state.snapshot.turns[0].items[0].text'),'b');assert.equal(run('$("message").value'),'保留草稿');assert.equal(run('state.uncertain'),null);assert.equal(run('state.readFailed'),true);passed++;
  context.testApi=async()=>view('c');run('api=testApi');fireRefresh();await new Promise(setImmediate);
  assert.equal(run('state.readFailed'),false);assert.equal(run('state.snapshot.turns[0].items[0].text'),'c');passed++;
  context.changed={...view('d'),mode:'delta',baseRevision:'wrong',order:['one'],upserts:[]};
  assert.throws(()=>run('applyView(changed)'));passed++;
  context.changed={...view('d'),instance:'other'};assert.throws(()=>run('applyView(changed)'));passed++;
  // Unknown journal results stay durable until an explicit human resolution.
  context.testApi=async()=>({state:'uncertain'});run('api=testApi;state.host={id:"host"};state.uncertain={sent:{actionId:"11111111-1111-4111-8111-111111111111"}}');
  await run('checkAction()');assert.ok(run('state.uncertain'));passed++;

  run('state.displayTurns=Array.from({length:90},(_,index)=>({id:"recent-"+index}));' +
      'state.historyCursor="page-a";state.snapshot={historyCursor:"page-a",turns:state.displayTurns};' +
      'state.view={epoch:"epoch"};state.readingHistory=false');
  const panel=document.getElementById('conversation');
  panel.scrollHeight=1500;
  const history=(turns,next,historyLoading=false)=>({mode:'history',instance:'test',threadId:'thread',epoch:'epoch',
    turns,header:{historyCursor:next,historyLoading}});
  const settle=()=>new Promise(setImmediate);
  reads=0;
  let finishHistory, historySignal;
  context.testApi=(url,request)=>{
    assert.equal(url,'/api/view/thread?cursor=page-a');
    historySignal=request.signal;
    reads++;
    return new Promise(resolve=>{finishHistory=resolve;});
  };
  run('api=testApi;scrollToLatest()');
  panel.onscroll();
  assert.equal(reads,0);
  panel.scrollTop=105;
  panel.onscroll();
  panel.scrollTop=80;
  panel.onscroll();
  assert.equal(reads,1);
  finishHistory(history(Array.from({length:24},(_,index)=>({id:'older-'+index})),'page-b'));
  await settle();
  assert.equal(run('state.displayTurns.length'),100);
  assert.equal(run('state.displayTurns[0].id'),'older-0');
  assert.equal(run('state.displayTurns[24].id'),'recent-0');
  assert.equal(run('state.historyCursor'),'page-b');
  passed++;

  reads=0;
  panel.scrollTop=0;
  context.testApi=(url,request)=>{
    assert.equal(url,'/api/view/thread?cursor=page-b');
    historySignal=request.signal;
    reads++;
    return new Promise(resolve=>{finishHistory=resolve;});
  };
  run('api=testApi');
  const touch=(x,y)=>({touches:[{clientX:x,clientY:y}]});
  panel.events.touchstart(touch(30,80));
  panel.events.touchmove(touch(32,30));
  assert.equal(reads,0);
  panel.events.touchmove(touch(31,110));
  assert.equal(reads,1,'A swipe toward older history also works when scrollTop is already zero');
  run('latest()');
  assert.equal(historySignal.aborted,true);
  finishHistory(history([{id:'late'}],null));
  await settle();
  assert.equal(run('state.readingHistory'),false);
  assert.equal(run('state.historyCursor'),'page-a');
  passed++;

  reads=0;
  context.testApi=async url=>{
    assert.equal(url,'/api/view/thread?cursor=page-a');
    reads++;
    return reads===1?history([],'page-a',true):history([{id:'ready'}],null);
  };
  run('api=testApi');
  panel.scrollTop=0;
  panel.events.wheel({deltaY:-100});
  await settle();
  assert.equal(reads,1);
  Array.from(timers.values()).find(timer=>timer.delay===650).callback();
  await settle();
  assert.equal(reads,2);
  assert.equal(run('state.displayTurns[0].id'),'ready');
  assert.equal(run('state.historyCursor'),null);
  assert.equal(run('state.historyError'),null);
  passed++;

  reads=0;
  context.testApi=async()=>{
    reads++;
    if(reads===1)throw Error('temporary history failure');
    return history([{id:'recovered'}],null);
  };
  run('api=testApi;latest()');
  panel.scrollTop=0;
  panel.events.wheel({deltaY:-30});
  await settle();
  panel.events.wheel({deltaY:-40});
  assert.equal(reads,1,'Network errors must not cause a request storm');
  assert.equal(run('state.historyError.message'),'temporary history failure');
  assert.equal(run('state.displayTurns.some(turn=>turn.id==="ready")'),false);
  document.getElementById('older-messages').onclick();
  await settle();
  assert.equal(reads,2);
  assert.equal(run('state.historyError'),null);
  assert.equal(run('state.displayTurns[0].id'),'recovered');
  passed++;

  console.log(JSON.stringify({passed,scope:'automatic bounded history, pending and failed reads, canceled paging, live delta fencing, durable uncertain operations'}));
})().catch(error=>{console.error(error);process.exitCode=1});
