'use strict';
const $ = id => document.getElementById(id);
const state = {session:null,host:null,threads:[],cursor:null,threadId:null,snapshot:null,projects:[],models:[],
  images:[],uploadedFiles:[],projectFiles:[],references:[],uploading:false,busy:false,eventSource:null,refreshTimer:null,refreshing:false,ime:false,imeGuard:false,
  uncertain:null,rendered:new Map(),workSections:new Map(),connection:true,initializing:true,retired:false,
  view:null,liveTurns:[],displayTurns:[],readingHistory:false,historyCursor:null,historyRead:null,historyError:null,historyOffset:0,
  dirty:false,readAbort:null,readFailed:false,readFailures:0,lastRead:0,needsInitial:false,
  modalEpoch:0,previewTrigger:null,reviewReceipts:new Map(),previewAbort:null,requestCards:new Map(),catalogRead:0,catalogPaged:false,
  messageReads:new Map(),messageReading:0,messagePumpPending:false,
  workspaceHost:null,workspaceReady:true,workspaceReadOnly:false,requestedThread:null,
  nativeReady:!String(navigator.userAgent||'').includes('CodexLinkNative/')};
const node = (tag, className, text) => {const value=document.createElement(tag);if(className)value.className=className;if(text!==undefined)value.textContent=text;return value;};
const show = (id, visible) => $(id).classList.toggle('hidden', !visible);
const uuid = () => typeof crypto.randomUUID==='function' ? crypto.randomUUID() : '10000000-1000-4000-8000-100000000000'.replace(/[018]/g,c=>(Number(c)^crypto.getRandomValues(new Uint8Array(1))[0]&15>>Number(c)/4).toString(16));
const windowsDrive = /^[a-z]:[\\/]/i;
const basename = path => {
  const value = String(path || '');
  return value.split(windowsDrive.test(value) ? /[\\/]/ : '/').filter(Boolean).slice(-1)[0] || '';
};
function hostPath(path, host=state.workspaceHost){
  if(!host||!path.startsWith('/api/'))return path;
  const url=new URL(path,location.origin);
  url.searchParams.set('linkHost',host);
  return url.pathname+url.search;
}
function toast(text){$('toast').textContent=text;show('toast',true);clearTimeout(toast.timer);toast.timer=setTimeout(()=>show('toast',false),4000);}
function notice(text, check=false){$('notice').replaceChildren(document.createTextNode(text));if(check){const button=node('button','', '查询操作结果');button.onclick=checkAction;const review=node('button','','人工核对');review.onclick=resolveUncertain;$('notice').append(button,review);}show('notice',!!text);}
function resolveUncertain(){const pending=state.uncertain;if(!pending)return;openModal('核对未确认的操作',body=>{body.append(node('p','field-hint','请先在当前会话或电脑端核对这次操作是否已执行，再选择对应结果。'),node('code','',pending.sent.actionId));const actions=node('div','detail-actions');for(const [label,executed] of [['已确认执行',true],['已确认未执行',false]]){const button=node('button','secondary-button',label);button.onclick=async()=>{if(state.uncertain!==pending)return;if(executed&&pending.record)await recoverAcknowledged(pending.record,{});state.uncertain=null;forgetAction();closeModal();notice(executed?'已记下人工核对结果。':'草稿已保留，可以编辑后手动发送。');updateComposer();scheduleRefresh();};actions.append(button);}body.append(actions);});}
async function api(path, options={}){
  const {timeoutMs=options.method?70000:45000,host=state.workspaceHost,...request}=options;
  const controller=new AbortController();const abort=()=>controller.abort();options.signal?.addEventListener('abort',abort,{once:true});if(options.signal?.aborted)abort();
  const timer=setTimeout(abort,timeoutMs);
  try{const response=await fetch(hostPath(path,host),{...request,credentials:'same-origin',signal:controller.signal,
      headers:{...(options.method?{'Content-Type':'application/json','X-CSRF-Token':state.session?.csrf||''}:{}),...options.headers}});
    const data=await response.json();if(!response.ok||data.error){const error=Error(data.message||'连接暂时不可用');error.code=data.error;error.status=response.status;throw error;}return data;
  }catch(error){if(error.name==='AbortError'){const timeout=Error(options.method?'电脑端尚未确认，请先查询操作结果':'会话读取超时，已保留当前内容，可点击重试');timeout.code=options.method?'delivery_uncertain':'read_timeout';throw timeout;}throw error;}finally{clearTimeout(timer);options.signal?.removeEventListener('abort',abort);}
}
function sidebar(open){$('sidebar').classList.toggle('open',open);show('scrim',open);}
function titleOf(thread){return thread.title||'未命名会话';}
function relativeTime(value){if(!value)return'';const stamp=typeof value==='number'?(value<1e12?value*1000:value):Date.parse(value);const days=Math.max(0,Math.floor((Date.now()-stamp)/86400000));return days===0?'今天':days===1?'昨天':days<7?days+' 天前':new Date(stamp).toLocaleDateString('zh-CN',{month:'numeric',day:'numeric'});}
function runtimeType(value){return typeof value==='object'?value?.type:value;}
function drawThreads(){
  if(typeof renderWorkspaceThreads==='function'){renderWorkspaceThreads();return;}
  const search=$('search').value.trim().toLowerCase();const fragment=document.createDocumentFragment();
  for(const thread of state.threads){if(search&&!String(thread.title+' '+thread.cwd).toLowerCase().includes(search))continue;
    const button=node('button','thread-row'+(thread.id===state.threadId?' selected':''));button.dataset.threadId=thread.id;
    button.append(node('div','thread-name',titleOf(thread)));const meta=node('div','thread-meta');const left=node('span','',basename(thread.cwd));
    const status=runtimeType(thread.status);if(['active','running','inProgress'].includes(status)){const running=node('span','thread-status');running.append(node('i','tiny-dot'),document.createTextNode('进行中'));meta.append(running);}else meta.append(left);
    meta.append(node('span','',relativeTime(thread.updatedAt)));button.append(meta);button.onclick=()=>selectThread(thread.id);fragment.append(button);
  }
  if(!fragment.childNodes.length)fragment.append(node('div','list-empty',search?'没有匹配的会话':'还没有会话，开始一件新工作吧。'));
  $('thread-list').replaceChildren(fragment);show('load-more',!!state.cursor&&!search);
}
async function loadThreads(more=false){
  const request=++state.catalogRead;const cursor=state.cursor;
  if(more&&!cursor)return;
  try{
    const data=await api('/api/threads'+(more?'?cursor='+encodeURIComponent(cursor):''));
    if(request!==state.catalogRead)return;
    const combined=more?[...state.threads,...data.threads]:[...data.threads,...state.threads];
    const rows=new Map();
    for(const thread of combined)if(!rows.has(thread.id))rows.set(thread.id,thread);
    state.threads=Array.from(rows.values());
    if(state.workspaceHost)saveHostCatalog(state.workspaceHost,state.threads);
    if(more)state.catalogPaged=true;
    if(more||!state.catalogPaged)state.cursor=data.nextCursor;
    drawThreads();
  }catch(error){if(request!==state.catalogRead)return;if(!state.threads.length&&!state.workspaceHost)$('thread-list').replaceChildren(node('div','list-empty',error.message));else if(more)toast(error.message);if(error.status===401)notice(error.message);}
}
function draftKey(id=state.threadId){return state.host?'codex-link:'+state.host.id+':'+(id||'new'):null;}
function referenceHost(value){return value?.hostId||'local';}
function referenceKey(value){return referenceHost(value)+'\0'+(typeof value==='string'?value:value?.threadId||value?.id);}
function remainingReferences(draft,sent){
  const sentKeys=new Set((sent||[]).map(referenceKey));
  return (draft||[]).filter(value=>!sentKeys.has(referenceKey(value)));
}
const textHash=async text=>Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(text)))).map(value=>value.toString(16).padStart(2,'0')).join('');
function pendingKey(){return state.host?'codex-link:'+state.host.id+':pending-action':null;}
async function rememberAction(sent){
  const record={actionId:sent.actionId,kind:sent.kind,threadId:sent.threadId||null};
  if(sent.kind==='new')record.projectId=sent.projectId;
  if(sent.kind==='send'){record.textHash=await textHash(sent.text||'');record.images=sent.attachments||[];record.references=sent.references||[];record.projectFiles=sent.projectFiles||[];record.uploadedFiles=(sent.uploadedFiles||[]).map(file=>file.id);}
  try{localStorage.setItem(pendingKey(),JSON.stringify(record));}
  catch(failure){const error=Error('无法记录投递状态，请检查手机可用存储后重试');error.status=409;throw error;}
  return record;
}
function forgetAction(){try{localStorage.removeItem(pendingKey());}catch(error){}}
function restorePendingAction(){
  if(state.uncertain)return;
  try{const record=JSON.parse(localStorage.getItem(pendingKey())||'null');
    if(record&&/^[A-Za-z0-9_-]{16,80}$/.test(record.actionId)){state.uncertain={sent:record,record,recovered:true};notice('有一次投递尚未核对，请先查询操作结果。',true);updateComposer();}
  }catch(error){}
}
async function recoverAcknowledged(record,result){
  if(record?.kind==='send'&&record.threadId){
    const key=draftKey(record.threadId);const original=localStorage.getItem(key)||'{}';let draft={};try{draft=JSON.parse(original);}catch(error){}
    const matches=await textHash(draft.text||'')===record.textHash;
    if((localStorage.getItem(key)||'{}')!==original)return;
    if(matches)draft.text='';
    draft.images=(draft.images||[]).filter(value=>!(record.images||[]).includes(value.id));
    draft.references=remainingReferences(draft.references,record.references);
    draft.projectFiles=(draft.projectFiles||[]).filter(value=>!(record.projectFiles||[]).includes(value.path));
    draft.uploadedFiles=(draft.uploadedFiles||[]).filter(value=>!(record.uploadedFiles||[]).includes(value.id));
    localStorage.setItem(key,JSON.stringify(draft));if(state.threadId===record.threadId)restoreDraft();
  }
  if(record?.kind==='new'&&result?.threadId)openCreatedChat(result.threadId,record.projectId);
  if(record?.kind==='fork'&&result?.threadId){loadThreads();selectThread(result.threadId);}
  if(record?.kind==='rename'&&result?.threadId&&typeof applyThreadRename==='function')applyThreadRename(result);
}
function saveDraft(){
  const key=draftKey();if(!key)return;
  try{localStorage.setItem(key,JSON.stringify({text:$('message').value,images:state.images,
    references:state.references,projectFiles:state.projectFiles,uploadedFiles:state.uploadedFiles}));}catch(error){}
}
function restoreDraft(){
  let saved={};
  try{saved=JSON.parse(localStorage.getItem(draftKey())||'{}')||{};}catch(error){}
  $('message').value=typeof saved.text==='string'?saved.text:'';
  state.images=Array.isArray(saved.images)?saved.images.filter(image=>/^[a-f0-9]{32}\.(png|jpg|webp)$/.test(image?.id||'')).slice(0,4):[];
  state.references=Array.isArray(saved.references)?saved.references.filter(chat=>typeof chat?.id==='string'&&
    typeof chat.title==='string'&&(chat.hostId===undefined||typeof chat.hostId==='string'&&chat.hostId.length<=160)).slice(0,5):[];
  state.projectFiles=Array.isArray(saved.projectFiles)?saved.projectFiles.filter(file=>typeof file?.path==='string'&&typeof file.name==='string').slice(0,8):[];
  state.uploadedFiles=Array.isArray(saved.uploadedFiles)?saved.uploadedFiles
    .filter(file=>/^[a-f0-9]{32}$/.test(file?.id||'')&&typeof file.name==='string')
    .slice(0,8-state.projectFiles.length):[];
  resizeMessage();drawImages();
}
window.codexExportDrafts=()=>{
  state.retired=true;cancelHistoryRead();stopMessageReads();updateComposer();saveDraft();
  const drafts={};
  const prefix=state.workspaceHost?'codex-link:workspace/':state.host&&'codex-link:'+state.host.id+':';
  if(prefix)for(let i=0;i<localStorage.length;i++){const key=localStorage.key(i);if(key.startsWith(prefix))drafts[key]=localStorage.getItem(key);}
  return {hostId:state.host?.id||null,workspaceHost:state.workspaceHost,workspace:!!state.workspaceHost,
    drafts,threadId:state.threadId||state.requestedThread};
};
window.codexImportDrafts=data=>{
  state.nativeReady=true;
  if(!state.host){window.codexPendingDrafts=data;return false;}
  const current=data?.hostId===state.host.id;
  const legacy=!!state.workspaceHost&&state.workspaceHost===workspace.primary&&!data?.workspace&&data?.hostId===state.session?.host?.id;
  const allHosts=!!state.workspaceHost&&data?.workspace;
  if(current||legacy||allHosts){
    const prefix=allHosts?'codex-link:workspace/':'codex-link:'+data.hostId+':';
    for(const [key,value] of Object.entries(data.drafts||{})){
      if(key.startsWith(prefix)&&typeof value==='string'&&value.length<1000000){
        const target=legacy?'codex-link:'+state.host.id+':'+key.slice(prefix.length):key;
        localStorage.setItem(target,value);
      }
    }
    if(typeof workspacePreferences==='function')workspacePreferences(true);
    restoreDraft();
    if((current||legacy)&&data.threadId&&!state.threadId&&!state.requestedThread)selectThread(data.threadId);
  }
  restorePendingAction();updateComposer();return !!(current||legacy||allHosts);
};
async function selectThread(id){
  saveDraft();
  if($('modal').classList.contains('file-modal')&&!$('modal').classList.contains('hidden'))closeModal();
  if(typeof closeMention==='function')closeMention();
  state.readAbort?.abort();cancelHistoryRead();stopMessageReads();state.threadId=id;state.snapshot=null;state.view=null;
  state.liveTurns=[];state.displayTurns=[];state.readingHistory=false;state.historyCursor=null;
  state.historyError=null;state.historyOffset=0;
  state.readFailed=false;state.readFailures=0;state.needsInitial=true;
  state.rendered.clear();state.workSections.clear();
  state.requestCards.clear();$('timeline').replaceChildren();$('requests').replaceChildren();
  sidebar(false);show('welcome',false);show('conversation',true);show('activation',false);show('history-hint',false);
  show('open-thread-actions',true);
  $('thread-title').textContent=titleOf(state.threads.find(thread=>thread.id===id)||{});
  $('thread-path').textContent='正在读取最近消息…';
  syncState('正在读取最近消息，工具详情按需打开。');drawThreads();restoreDraft();updateComposer();
  await refreshSnapshot(true);
}
function syncState(text,error=false){$('sync-text').textContent=text;show('sync-state',!!text);$('sync-state').classList.toggle('sync-error',error);$('retry-sync').disabled=state.refreshing;}
function scheduleRefresh(delay=600){state.dirty=true;clearTimeout(state.refreshTimer);state.refreshTimer=setTimeout(()=>{state.refreshTimer=null;refreshSnapshot(false);},Math.max(delay,600-(Date.now()-state.lastRead)));}
function applyView(data){
  if(data.threadId!==state.threadId||data.instance!==state.session.instance)throw Error('会话连接已变化，请重新连接');
  let turns;
  if(data.mode==='delta'){
    if(!state.view||data.baseRevision!==state.view.revision||data.epoch!==state.view.epoch)throw Error('同步位置已变化，正在重新读取最近消息');
    const values=new Map(state.liveTurns.map(turn=>[turn.id,turn]));for(const turn of data.upserts)values.set(turn.id,turn);
    turns=data.order.map(id=>values.get(id));if(turns.some(turn=>!turn))throw Error('会话增量缺失，正在重新读取');
  }else turns=data.turns||[];
  state.view={revision:data.revision,epoch:data.epoch};state.liveTurns=turns;
  if(!state.readingHistory){state.displayTurns=turns;state.historyCursor=data.header.historyCursor;}
  else{const updates=new Map(turns.map(turn=>[turn.id,turn]));state.displayTurns=state.displayTurns.map(turn=>updates.get(turn.id)||turn);}
  state.snapshot={...data.header,turns:state.displayTurns};
}
async function refreshSnapshot(initial=false){
  if(!state.threadId||state.retired||document.hidden)return;
  if(state.refreshing){state.dirty=true;return;}
  const identity=state.threadId;state.refreshing=true;state.dirty=false;state.lastRead=Date.now();state.readAbort=new AbortController();$('retry-sync').disabled=true;
  try{const since=state.view?'?since='+encodeURIComponent(state.view.revision):'';const data=await api('/api/view/'+encodeURIComponent(identity)+since,{signal:state.readAbort.signal});if(identity!==state.threadId)return;
    try{applyView(data);}catch(error){state.view=null;state.dirty=true;throw error;}
    state.readFailed=false;state.readFailures=0;drawSnapshot(initial||state.needsInitial);state.needsInitial=false;
    if(state.snapshot.loading){syncState('正在接入电脑会话，已有内容可以先阅读。');scheduleRefresh(1500);}
    else if(state.snapshot.syncMessage)syncState(state.snapshot.syncMessage,true);
    else syncState('');
  }catch(error){if(identity===state.threadId){state.readFailed=true;state.readFailures++;syncState(error.message||'读取暂时中断，当前内容和草稿已保留。',true);show('activation',!state.snapshot?.live);updateComposer();scheduleRefresh(Math.min(30000,1500*2**Math.min(state.readFailures,5)));}}
  finally{state.refreshing=false;$('retry-sync').disabled=false;if(identity!==state.threadId||state.dirty){if(identity!==state.threadId)scheduleRefresh();else if(!state.refreshTimer)scheduleRefresh();}}
}
const HISTORY_TOP_THRESHOLD = 160;
const HISTORY_RETRY_DELAYS = [650, 1300, 2600, 5000, 8000, 12000];

function updateHistoryHint() {
  const loading = !!state.historyRead, error = state.historyError;
  $('history-status').textContent = loading ? '正在读取更早消息…' : error?.message || '';
  $('history-hint').classList.toggle('history-loading', loading);
  $('older-messages').textContent = error?.reset ? '回到最新消息' : '重试读取';
  show('older-messages', !!error && !loading);
  show('history-hint', loading || !!error);
}

function cancelHistoryRead() {
  if (!state.historyRead) return;
  state.historyRead.abort();
  state.historyRead = null;
  updateHistoryHint();
}

function waitForHistory(signal, delay) {
  return new Promise(resolve => {
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', done);
      resolve();
    };
    const timer = setTimeout(done, delay);
    signal.addEventListener('abort', done, {once: true});
  });
}

function historyAnchor(panel) {
  const top = panel.getBoundingClientRect().top;
  const firstVisible = rows => Array.from(rows).find(row => row.getBoundingClientRect().bottom > top);
  const row = firstVisible($('timeline').children);
  if (!row) return;
  const insideWork = row.dataset.work && row.open && row.firstElementChild.getBoundingClientRect().bottom <= top;
  const anchor = (insideWork && firstVisible(row.lastElementChild.children)) || row;
  return {work: row.dataset.work, turn: anchor.dataset.turn, top: anchor.getBoundingClientRect().top};
}

function restoreHistoryAnchor(panel, anchor) {
  if (anchor) {
    const work = state.workSections.get(anchor.work);
    const row = anchor.turn ? (work?.records || state.rendered).get(anchor.turn)?.element : work?.element;
    if (row?.isConnected) panel.scrollTop += row.getBoundingClientRect().top - anchor.top;
  }
  state.historyOffset = Math.max(0, panel.scrollTop);
}

async function loadOlder(retry = false) {
  if (state.historyRead || state.historyError && !retry || !state.historyCursor || !state.snapshot ||
      !state.threadId || state.retired || document.hidden || !state.workspaceReady) return;
  const identity = state.threadId, cursor = state.historyCursor, epoch = state.view?.epoch;
  const panel = $('conversation'), controller = new AbortController();
  const valid = () => state.historyRead === controller && state.threadId === identity && !controller.signal.aborted;
  const nearHistory = () => panel.scrollTop <= HISTORY_TOP_THRESHOLD + panel.clientHeight;
  state.historyRead = controller;
  state.historyError = null;
  updateHistoryHint();
  let anchor;
  try {
    const path = '/api/view/' + encodeURIComponent(identity) + '?cursor=' + encodeURIComponent(cursor);
    for (let attempt = 0; valid() && nearHistory(); attempt++) {
      const data = await api(path, {signal: controller.signal});
      if (!valid() || !nearHistory()) return;
      if (data.mode !== 'history' || data.instance !== state.session?.instance || data.threadId !== identity ||
          data.epoch !== epoch || state.view?.epoch !== epoch) {
        const error = Error('历史位置已变化，请回到最新消息后继续');
        error.code = 'history_changed';
        throw error;
      }
      const next = data.header.historyCursor;
      const known = new Set(state.displayTurns.map(turn => turn.id));
      const earlier = (data.turns || []).filter(turn => !known.has(turn.id));
      if (!earlier.length && data.header.historyLoading && next && attempt < HISTORY_RETRY_DELAYS.length) {
        await waitForHistory(controller.signal, HISTORY_RETRY_DELAYS[attempt]);
        continue;
      }
      if (!earlier.length && (data.header.historyLoading && next || next === cursor)) {
        throw Error(data.header.syncMessage || '电脑上的更早消息暂时未就绪');
      }
      if (earlier.length) {
        anchor = historyAnchor(panel);
        state.readingHistory = true;
        state.displayTurns = [...earlier, ...state.displayTurns].slice(0, 100);
        state.snapshot = {...state.snapshot, turns: state.displayTurns};
      }
      state.historyCursor = next;
      if (earlier.length) drawSnapshot(false);
      return;
    }
  } catch (error) {
    if (valid()) state.historyError = {message: error.message || '暂时无法读取更早消息',
      reset: ['history_changed', 'cursor_expired'].includes(error.code)};
  } finally {
    if (valid()) {
      state.historyRead = null;
      updateHistoryHint();
      if (anchor) restoreHistoryAnchor(panel, anchor);
    }
  }
}

function watchHistory(panel) {
  panel.onscroll = () => {
    const top = Math.max(0, panel.scrollTop);
    const towardHistory = top < state.historyOffset;
    state.historyOffset = top;
    show('jump-latest', state.readingHistory || !nearBottom());
    queueMessageReads();
    if (towardHistory && top <= HISTORY_TOP_THRESHOLD) loadOlder();
  };
  // At the top there may be no scroll event, including when the first page fits on screen.
  const atTop = () => panel.scrollTop <= 2;
  panel.addEventListener('wheel', event => {
    if (!event.ctrlKey && event.deltaY < 0 && atTop()) loadOlder();
  }, {passive: true});
  let start;
  panel.addEventListener('touchstart', event => {
    start = event.touches.length === 1 ? event.touches[0] : null;
  }, {passive: true});
  panel.addEventListener('touchmove', event => {
    if (!start || event.touches.length !== 1) return;
    const touch = event.touches[0], dy = touch.clientY - start.clientY;
    if (dy > 12 && dy > Math.abs(touch.clientX - start.clientX) && atTop()) {
      start = null;
      loadOlder();
    }
  }, {passive: true});
  panel.addEventListener('keydown', event => {
    if (event.target === panel && ['ArrowUp', 'PageUp', 'Home'].includes(event.key) && atTop()) loadOlder();
  });
}

function nearBottom(){const panel=$('conversation');return panel.scrollHeight-panel.scrollTop-panel.clientHeight<140;}
function scrollToLatest() {
  const panel = $('conversation');
  panel.scrollTop = panel.scrollHeight;
  state.historyOffset = panel.scrollTop;
  show('jump-latest', false);
}
function latest() {
  cancelHistoryRead();
  state.historyError = null;
  updateHistoryHint();
  if (state.readingHistory) {
    state.readingHistory = false;
    state.displayTurns = state.liveTurns;
    state.historyCursor = state.snapshot?.historyCursor;
    state.snapshot = {...state.snapshot, turns: state.displayTurns};
    drawSnapshot(false);
  }
  scrollToLatest();
}
function mediaUrl(value){if(typeof value!=='string')return null;if(/^\/api\/media\?upload=[a-f0-9]{32}\.(png|jpg|webp)$/.test(value))return hostPath(value);
  if(/^data:image\/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(value)&&value.length<12000000)return value;
  if(/^https?:/i.test(value)){try{const url=new URL(value);if(url.origin===location.origin&&url.pathname==='/api/media')return state.workspaceHost?hostPath(url.pathname+url.search):url.href;}catch(error){}return null;}
  if (value.startsWith('file://')) {
    try {
      const file = new URL(value);
      if (file.hostname) return null;
      value = decodeURIComponent(file.pathname);
      if (windowsDrive.test(value.slice(1))) value = value.slice(1);
    } catch (error) { return null; }
  }
  if (!state.threadId || !value || value.includes('\0') ||
      (/^[a-z][a-z0-9+.-]*:/i.test(value) && !windowsDrive.test(value))) return null;
  if (windowsDrive.test(value)) value = value.replace(/\\/g, '/');
  return hostPath('/api/media?thread='+encodeURIComponent(state.threadId)+'&path='+encodeURIComponent(value));}

function isPreviewText(path){
  return /\.(txt|md|markdown|rst|log|py|js|ts|jsx|tsx|css|html|json|jsonl|csv|tsv|ya?ml|toml|ini|tex|bib|sh|c|cpp|h|rs|go|java|sql)$/i.test(path)||
    ['Makefile','Dockerfile','README','LICENSE'].includes(basename(path));
}
function fileLineReference(path){
  const match=/^(.+?)(?::([1-9][0-9]{0,8})(?::[1-9][0-9]{0,8})?|#L([1-9][0-9]{0,8}))$/.exec(path);
  if(!match||!(/[\\/]/.test(match[1])||/\.[a-z0-9_-]+$/i.test(match[1])||isPreviewText(match[1])))return {path,line:null};
  return {path:match[1],line:Number(match[2]||match[3])};
}
function linkedFileReference(destination){
  const pdf=/^(.+\.pdf)#page=([1-9][0-9]{0,5})(?:&[^#\s]*)?$/i.exec(destination);
  return pdf?{path:pdf[1],line:null,page:Number(pdf[2])}:{...fileLineReference(destination),page:null};
}
function isHtmlFile(path){return /\.html?$/i.test(path);}

function openFileModal(title, kind, build){
  const trigger=state.previewTrigger||document.activeElement;
  openModal(title,build);
  state.previewTrigger=trigger;
  $('modal').classList.add('file-modal',kind);
  const close=$('close-modal');
  close.textContent='返回会话';
  close.setAttribute('aria-label','返回会话');
  close.focus({preventScroll:true});
}
function openImage(url,alt='图片'){
  openFileModal('图片预览','image-modal',body=>{
    const status=node('p','field-hint','正在读取图片…');
    const full=node('img','image-viewer');
    full.alt=alt;
    full.hidden=true;
    full.onload=()=>{full.hidden=false;status.remove();};
    full.onerror=()=>{status.textContent='图片暂时无法读取';};
    full.src=url;
    body.append(status,full);
  });
}

const textPreviewBytes=32*1024;
async function readFileText(url,signal){
  const response=await fetch(url,{credentials:'same-origin',redirect:'error',cache:'no-store',signal,
    headers:{Range:'bytes=0-'+(textPreviewBytes-1)}});
  try{
    const range=response.headers.get('Content-Range');
    if(response.status===416&&range==='bytes */0')return {text:'',truncated:false};
    if(!response.ok){
      const messages={401:'连接已失效，请重新连接后查看',403:'当前会话无法读取此文件',404:'文件不存在或当前账号无法读取',413:'文件过大，请在电脑端打开'};
      throw Error(messages[response.status]||'文件暂时无法预览');
    }
    const length=response.headers.get('Content-Length')||'';
    if(!/^\d{1,5}$/.test(length)||Number(length)>textPreviewBytes)throw Error('此文件暂时无法分段预览');
    const size=Number(length);
    let truncated=false;
    if(response.status===206){
      const rangeParts=/^bytes 0-([0-9]{1,5})\/([0-9]{1,10})$/.exec(range||'');
      if(!rangeParts||Number(rangeParts[1])+1!==size||Number(rangeParts[2])<size)throw Error('预览范围无效');
      truncated=Number(rangeParts[2])>size;
    }else if(response.status!==200||range)throw Error('预览范围无效');
    if(size===0)return {text:'',truncated:false};
    const reader=response.body?.getReader();
    if(!reader)throw Error('此设备暂时无法分段预览');
    const bytes=new Uint8Array(size);
    let offset=0;
    try{
      for(;;){
        const {done,value}=await reader.read();
        if(done)break;
        if(value.length>size-offset)throw Error('预览范围无效');
        bytes.set(value,offset);
        offset+=value.length;
      }
      if(offset!==size)throw Error('文件预览传输中断');
    }finally{reader.releaseLock();}
    try{
      const text=new TextDecoder('utf-8',{fatal:true}).decode(bytes,{stream:truncated});
      if(text.includes('\0'))throw Error();
      return {text,truncated};
    }catch(error){throw Error('此文件无法作为 UTF-8 文本预览');}
  }finally{response.body?.cancel().catch(()=>{});}
}
function openFileText(url,name,line){
  openFileModal(name,'text-modal',body=>{
    const epoch=state.modalEpoch,thread=state.threadId;
    const valid=()=>epoch===state.modalEpoch&&thread===state.threadId&&!state.retired;
    const status=node('p','field-hint','正在读取文件…');
    const retry=node('button','text-button hidden','重新读取');
    const actions=node('div','file-actions');
    actions.append(downloadLink(url,name),retry);
    const content=node('pre','detail-text file-preview-text');
    content.hidden=true;
    body.append(actions,status,content);
    const load=async()=>{
      const controller=new AbortController();
      state.previewAbort=controller;
      retry.classList.add('hidden');status.textContent='正在读取文件…';
      const timeout=setTimeout(()=>controller.abort(),12000);
      try{
        const {text,truncated}=await readFileText(url,controller.signal);
        if(!valid())return;
        content.hidden=!text;
        const lines=text.split('\n');
        const located=!!text&&line>0&&line<=lines.length;
        if(located){
          const before=lines.slice(0,line-1).join('\n');
          const mark=node('mark','file-preview-line',lines[line-1]||' ');
          const after=lines.slice(line).join('\n');
          content.replaceChildren(document.createTextNode(line>1?before+'\n':''),mark,
            document.createTextNode(line<lines.length?'\n'+after:''));
          content.scrollTop=Math.max(0,mark.offsetTop-content.clientHeight/3);
        }else content.textContent=text;
        const notes=[];
        if(!text)notes.push('文件为空');
        else if(located)notes.push('第 '+line+' 行');
        else if(line)notes.push('第 '+line+' 行不在当前预览中');
        if(truncated)notes.push('预览前 32 KiB，可下载全文');
        status.textContent=notes.join(' · ');
        status.hidden=!notes.length;
      }catch(error){
        if(!valid())return;
        status.textContent=error.name==='AbortError'?'读取文件超时，可重试':error.message;
        retry.classList.remove('hidden');
      }finally{clearTimeout(timeout);}
    };
    retry.onclick=load;
    load();
  });
}
function image(value,alt='图片'){const url=mediaUrl(value);if(!url)return node('span','','[图片] '+alt);const img=node('img','message-image');const fullImage=()=>openImage(url,alt);img.src=url.startsWith('data:')?url:url+(url.includes('?')?'&':'?')+'preview=1';img.alt=alt+'（点按读取原图）';img.loading='lazy';img.onclick=fullImage;img.onerror=()=>{const fallback=node('button','secondary-button','预览暂不可用 · 读取原图');fallback.onclick=fullImage;img.replaceWith(fallback);};return img;}
function localWebsite(value){
  if(typeof value!=='string'||!/^http:\/\//i.test(value)||value.length>4096)return null;
  try{
    const url=new URL(value);
    return ['localhost','127.0.0.1','[::1]'].includes(url.hostname)&&!url.username&&!url.password&&
      url.origin!==location.origin?url:null;
  }catch(error){return null;}
}
function sitePreviewSupported(){return String(navigator.userAgent||'').includes('CodexLinkSites/1');}
function sitePreviewPath(url){return hostPath('/api/site-preview/start?url='+encodeURIComponent(url.href));}
function enterWebsite(){
  openModal('打开电脑网页',body=>{
    const input=node('input');
    input.type='url';input.placeholder='http://localhost:3000/';
    const open=node('a','primary-button','打开网页');
    const error=node('p','field-hint','网页在当前会话所在的电脑上打开。');
    const update=()=>{
      const url=localWebsite(input.value.trim());
      if(url)open.href=sitePreviewPath(url);
      else open.removeAttribute('href');
    };
    open.onclick=event=>{
      if(!localWebsite(input.value.trim())){
        event.preventDefault();error.textContent='请输入这台电脑上的 HTTP 本机网页地址。';
        return;
      }
      const epoch=state.modalEpoch;
      setTimeout(()=>{if(epoch===state.modalEpoch)closeModal();},0);
    };
    input.addEventListener('input',update);
    body.append(field('网页地址',input),error,open);
    input.focus();
  });
}
function markdownLink(label,destination){
  const website=localWebsite(destination);
  if(website&&sitePreviewSupported()){
    const link=node('a','',label||website.href);
    link.href=sitePreviewPath(website);
    link.title='在会话所在电脑打开 '+website.host;
    return link;
  }
  if(website){
    const link=node('a','',label||website.href);
    link.href='#';
    link.onclick=event=>{event.preventDefault();toast('请用新版 Codex Link 打开电脑本机网页。');};
    return link;
  }
  let target=null,line=null,page=null;
  const linkedUrl=/^https?:/i.test(destination);
  if(linkedUrl){
    try{
      const url=new URL(destination);
      if(!url.username&&!url.password)target=url.origin===location.origin?mediaUrl(destination):url.href;
    }catch(error){}
  }else{
    const ref=linkedFileReference(destination);
    let path=ref.path;
    if(!/^file:\/\//i.test(path)){
      if(!windowsDrive.test(path))path=path.replace(/\\([()])/g,'$1');
      try{path=decodeURIComponent(path);}catch(error){}
    }
    target=mediaUrl(path);
    line=ref.line;
    page=ref.page;
  }
  if(!target)return document.createTextNode(label||destination);
  const file=new URL(target,location.origin);
  let path=file.searchParams.get('path')||file.searchParams.get('upload')||'';
  let preview=null;
  if(file.origin===location.origin&&file.pathname==='/api/media'&&file.searchParams.get('download')!=='1'){
    if(linkedUrl&&file.searchParams.has('path')){
      const ref=linkedFileReference(path);
      if(ref.path!==path){
        ({path,line,page}=ref);
        file.searchParams.set('path',path);
        target=file.pathname+file.search;
      }
    }
    if(/\.pdf$/i.test(path))preview=(url,name)=>openPdf(url,name,null,page||1);
    else if(isHtmlFile(path))preview=openHtml;
    else if(/\.(png|jpe?g|gif|webp)$/i.test(path))preview=openImage;
    else if(isPreviewText(path))preview=()=>openFileText(target,basename(path)||label||'文件预览',line);
  }else if(file.protocol==='data:')preview=openImage;
  const anchor=node('a','',label||destination);
  anchor.href=target;
  anchor.rel='noopener noreferrer';
  if(preview){
    anchor.setAttribute('aria-haspopup','dialog');
    anchor.onclick=event=>{event.preventDefault();preview(target,label||basename(path)||'图片');};
  }
  return anchor;
}
function downloadLink(url,name,label='下载原文件'){const link=node('a','secondary-button',label),target=new URL(url,location.origin);if(target.origin===location.origin&&target.pathname==='/api/media'&&!target.searchParams.has('download')){url=target.pathname+target.search+(target.search?'&':'?')+'download=1';}link.href=url;link.download=name;const agent=String(navigator.userAgent||'');const version=agent.match(/CodexLinkNative\/(\d+)\.(\d+)\.(\d+)/);const oldNative=agent.includes('CodexLinkNative/')&&(!version||Number(version[1])===0&&(Number(version[2])<2||Number(version[2])===2&&Number(version[3])<1));const pdf=/\.pdf$/i.test(new URL(url,location.origin).searchParams.get('path')||name);if(oldNative&&pdf){link.textContent='下载需升级客户端';link.onclick=event=>{event.preventDefault();toast('当前客户端的大文件下载可能中断。在线预览可用；完整下载请覆盖升级 0.2.1。');};}return link;}
function fileCard(file){
  const url=mediaUrl(file.path);
  if(!url)return node('span','field-hint','文件暂时无法读取');
  const name=file.name||basename(file.path),kind=file.kind==='pdf'?'PDF':isHtmlFile(file.path)?'HTML':'';
  const card=node('div','file-card'),icon=node('span','file-type',kind||'FILE'),content=node('div','file-description');
  const actions=node('div','file-actions');
  content.append(node('strong','file-name',name));
  if(kind){
    const preview=node('button','primary-button','查看 '+kind);
    preview.onclick=()=>kind==='PDF'?openPdf(url,name):openHtml(url,name);
    actions.append(preview);
  }
  actions.append(downloadLink(url,name));content.append(actions);card.append(icon,content);return card;
}

function htmlFrameSupported(){
  const agent=String(navigator.userAgent||'');
  const mac=agent.match(/CodexLinkMac\/(\d+)\.(\d+)\.(\d+)/);
  const version=mac||agent.match(/CodexLinkNative\/(\d+)\.(\d+)\.(\d+)/);
  if(!version)return !/CodexLink(?:Mac|Native)\//.test(agent);
  const [,major,minor,patch]=version.map(Number);
  return major>0||minor>2||minor===2&&patch>=(mac?4:18);
}
function openHtml(url,name='HTML',onBack=null){
  const original=new URL(url,location.origin);
  if(original.origin!==location.origin||original.pathname!=='/api/media'||!original.searchParams.has('thread')||!original.searchParams.has('path'))return;
  const query=new URLSearchParams();
  for(const key of ['thread','path','project','linkHost']){
    const value=original.searchParams.get(key);
    if(value!==null)query.set(key,value);
  }
  openHtmlPreview('/api/html-preview?'+query,name,body=>{
    const toolbar=node('div','html-toolbar');
    const source=node('button','secondary-button','查看源码');
    source.onclick=()=>openFileText(url,basename(original.searchParams.get('path'))||name);
    if(onBack){
      const back=node('button','text-button','‹ 返回文件');back.onclick=onBack;toolbar.append(back);
    }
    toolbar.append(source,downloadLink(url,basename(original.searchParams.get('path'))||name));
    body.append(toolbar);
  });
}
function openHtmlPreview(target,name,toolbar=null){
  openFileModal('HTML 预览','html-modal',body=>{
    const controller=new AbortController(),epoch=state.modalEpoch;
    state.previewAbort=controller;
    const valid=()=>epoch===state.modalEpoch&&!state.retired;
    if(toolbar)toolbar(body);
    const status=node('p','field-hint html-status','正在读取 HTML…');
    status.setAttribute('role','status');
    body.append(status);
    if(!htmlFrameSupported()){
      status.textContent='请更新 Codex Link 后打开交互预览。';
      return;
    }
    fetch(target,{method:'HEAD',credentials:'same-origin',redirect:'error',cache:'no-store',signal:controller.signal})
      .then(response=>{
        if(!valid())return;
        if(!response.ok||response.headers.get('X-Codex-Link-Preview')!=='isolated-html-v1'){
          const messages={401:'当前连接已失效。',403:'当前会话无法读取此文件。',413:'HTML 预览超过大小上限。',415:'HTML 请保存为 UTF-8。'};
          status.textContent=messages[response.status]||'此文件或电脑端的 HTML 预览暂时不可用。';
          return;
        }
        const frame=node('iframe','html-page');
        frame.title=name;
        frame.setAttribute('sandbox','allow-scripts');
        frame.referrerPolicy='no-referrer';
        frame.onload=()=>{if(valid())status.hidden=true;};
        frame.src=target;
        body.append(frame);
      })
      .catch(error=>{if(valid()&&error.name!=='AbortError')status.textContent='暂时无法读取 HTML。';});
  });
}
function openPdf(url,name='PDF',onBack=null,initialPage=1){
  const parsed=new URL(url,location.origin);if(parsed.origin!==location.origin||parsed.pathname!=='/api/media'||!parsed.searchParams.has('thread')||!parsed.searchParams.has('path'))return;
  const downloadName=basename(parsed.searchParams.get('path'))||name;
  const query=parsed.searchParams.toString(),identity=state.threadId;
  openFileModal('PDF 预览','pdf-modal',body=>{const epoch=state.modalEpoch,controller=new AbortController();state.previewAbort=controller;const valid=()=>epoch===state.modalEpoch&&identity===state.threadId&&!state.retired;
    if(onBack){const back=node('button','text-button','‹ 返回文件');back.onclick=onBack;body.append(back);}
    const header=node('div','pdf-description'),filename=node('strong','pdf-filename',name),info=node('span','field-hint','正在读取PDF信息…'),download=downloadLink(url,downloadName),toolbar=node('div','pdf-toolbar'),previous=node('button','secondary-button','上一页'),next=node('button','secondary-button','下一页'),pageInput=node('input','pdf-page-input'),total=node('span','pdf-page-total','/ —'),go=node('button','secondary-button','跳转'),zoomOut=node('button','secondary-button','缩小'),zoomIn=node('button','secondary-button','放大'),fit=node('button','secondary-button','适合宽度'),status=node('p','pdf-status','正在准备预览…'),retry=node('button','text-button','重新读取PDF'),viewport=node('div','pdf-viewport'),pageImage=node('img','pdf-page');
    let metadata=null,page=initialPage,zoom=1,loading=false,attempt=0;
    pageInput.type='number';pageInput.min='1';pageInput.inputMode='numeric';pageInput.value=String(page);pageInput.setAttribute('aria-label','PDF页码');pageImage.alt='PDF第'+page+'页';retry.classList.add('hidden');header.append(filename,info,download);const navigation=node('div','pdf-navigation'),zoomTools=node('div','pdf-zoom-tools');navigation.append(previous,pageInput,total,go,next);zoomTools.append(zoomOut,zoomIn,fit);toolbar.append(navigation,zoomTools);viewport.append(pageImage);body.append(header,toolbar,status,retry,viewport,node('p','field-hint','在线预览按页读取；下载原文件后可离线阅读。'));
    const controls=()=>{previous.disabled=loading||!metadata||page<=1;next.disabled=loading||!metadata||page>=metadata.pages;pageInput.disabled=loading||!metadata;go.disabled=loading||!metadata;zoomOut.disabled=zoom<=1;zoomIn.disabled=zoom>=4;};
    const zoomTo=value=>{const before=zoom;zoom=Math.max(1,Math.min(4,value));for(let scale=2;scale<=4;scale++)viewport.classList.toggle('pdf-zoom-'+scale,zoom===scale);viewport.scrollLeft=(viewport.scrollLeft+viewport.clientWidth/2)*zoom/before-viewport.clientWidth/2;viewport.scrollTop=(viewport.scrollTop+viewport.clientHeight/2)*zoom/before-viewport.clientHeight/2;controls();};
    const loadPage=value=>{if(!metadata||!valid())return;const target=Number(value);if(!Number.isInteger(target)||target<1||target>metadata.pages){toast('请输入 1 到 '+metadata.pages+' 之间的页码');pageInput.value=String(page);return;}page=target;loading=true;attempt++;pageInput.value=String(page);status.textContent='正在读取第 '+page+' 页…';retry.classList.add('hidden');controls();pageImage.alt='PDF第'+page+'页';pageImage.onload=()=>{if(!valid())return;loading=false;viewport.scrollTop=0;viewport.scrollLeft=0;status.textContent='第 '+page+' / '+metadata.pages+' 页';controls();};pageImage.onerror=()=>{if(!valid())return;loading=false;status.textContent='本页暂时无法预览，可重试或下载原文件。';retry.classList.remove('hidden');controls();};pageImage.src='/api/pdf/page?'+query+'&page='+page+'&version='+encodeURIComponent(metadata.version)+'&attempt='+attempt;};
    const load=async()=>{loading=true;retry.classList.add('hidden');status.textContent='正在读取PDF信息…';controls();try{const data=await api('/api/pdf?'+query,{signal:controller.signal});if(!valid())return;metadata=data;filename.textContent=data.name||name;info.textContent=data.pages+' 页 · '+(data.bytes>=1048576?(data.bytes/1048576).toFixed(1)+' MB':Math.max(1,Math.ceil(data.bytes/1024))+' KB');total.textContent='/ '+data.pages;pageInput.max=String(data.pages);loadPage(Math.min(page,data.pages));}catch(error){if(valid()){loading=false;info.textContent='PDF暂时无法预览';status.textContent=error.message;retry.classList.remove('hidden');controls();}}};
    previous.onclick=()=>loadPage(page-1);next.onclick=()=>loadPage(page+1);go.onclick=()=>loadPage(pageInput.value);pageInput.onkeydown=event=>{if(event.key==='Enter'){event.preventDefault();loadPage(pageInput.value);}};zoomOut.onclick=()=>zoomTo(zoom-1);zoomIn.onclick=()=>zoomTo(zoom+1);fit.onclick=()=>{zoomTo(1);viewport.scrollLeft=0;};retry.onclick=load;controls();load();
  });
}
function inline(text,container,depth=0,math=null){if(depth>4||text.length>8192&&(!math||window.CodexMath.restore(text,math).length>8192)){container.append(document.createTextNode(math?window.CodexMath.restore(text,math):text));return;}
  const pattern=/(\x60[^\x60\n]+\x60|!?\[[^\]\n]*\]\((?:<[^<>\n]+>|(?:[^()\\\n]|\\[^\n]|\([^()\n]*\))+)\)|\*\*[^*\n]+\*\*|\*[^*\n]+\*)/g;let cursor=0;
  const tokens=math?new RegExp(math.pattern.source+'|'+pattern.source,'g'):pattern;
  for(const match of text.matchAll(tokens)){container.append(document.createTextNode(text.slice(cursor,match.index)));const token=match[0];
    if(math?.formulas.has(token))container.append(window.CodexMath.create(math.formulas.get(token),math));
    else if(token.startsWith('`'))container.append(node('code','',token.slice(1,-1)));
    else if(token.startsWith('**')){const element=node('strong');inline(token.slice(2,-2),element,depth+1,math);container.append(element);}
    else if(token.startsWith('*')){const element=node('em');inline(token.slice(1,-1),element,depth+1,math);container.append(element);}
    else{const link=token.match(/^(!?)\[([^\]]*)\]\((.+)\)$/);const destination=link[3].replace(/^<|>$/g,'').trim();
      container.append(link[1]?image(destination,link[2]):markdownLink(link[2],destination));}
    cursor=match.index+token.length;
  }container.append(document.createTextNode(text.slice(cursor)));}
function fencedCode(language, source, closed){
  const block=node('div','code-block'),heading=node('div','code-heading'),copy=node('button','copy-button','复制');
  const pre=node('pre'),code=node('code','',source);
  copy.type='button';
  heading.append(node('span','',language||'代码'),copy);
  pre.append(code);block.append(heading,pre);
  copy.onclick=async()=>{
    try{await navigator.clipboard.writeText(source);copy.textContent='已复制';setTimeout(()=>copy.textContent='复制',1500);}
    catch(error){toast('长按代码即可选择复制');}
  };
  if(closed&&language.toLowerCase()==='mermaid')window.CodexFlowchart?.attach(block,heading,pre,source);
  return block;
}
function markdown(text){const wrapper=node('div','assistant-text'),source=String(text||'').replace(/\r\n/g,'\n'),math=window.CodexMath?.prepare(source);const lines=(math?.text||source).split('\n');let index=0;
  while(index<lines.length){const line=lines[index];if(!line.trim()){index++;continue;}
    const formula=math?.formulas.get(line.trim());if(formula?.display){wrapper.append(window.CodexMath.create(formula,math));index++;continue;}
    const fence=line.match(/^\s*```([^`]*)$/);
    if(fence){
      const body=[];index++;
      while(index<lines.length&&!/^\s*```/.test(lines[index]))body.push(lines[index++]);
      const closed=/^\s*```\s*$/.test(lines[index]||'');
      index++;
      wrapper.append(fencedCode(fence[1].trim(),body.join('\n'),closed));
      continue;
    }
    const heading=line.match(/^(#{1,4})\s+(.+)/);if(heading){const element=node('h'+heading[1].length);inline(heading[2],element,0,math);wrapper.append(element);index++;continue;}
    if(/^\s*[-*_]{3,}\s*$/.test(line)){wrapper.append(node('hr'));index++;continue;}
    if(line.includes('|')&&index+1<lines.length&&/^\s*\|?\s*:?-+/.test(lines[index+1])){const table=node('table','markdown-table');const row=(content,tag)=>{const tr=node('tr');for(const cell of content.trim().replace(/^\||\|$/g,'').split('|')){const td=node(tag);inline(cell.trim(),td,0,math);tr.append(td);}table.append(tr);};row(line,'th');index+=2;while(index<lines.length&&lines[index].includes('|')&&lines[index].trim()){row(lines[index++],'td');}wrapper.append(table);continue;}
    if(/^\s*([-*+] |\d+\. )/.test(line)){const ordered=/^\s*\d+\. /.test(line),list=node(ordered?'ol':'ul');while(index<lines.length&&/^\s*([-*+] |\d+\. )/.test(lines[index])){const item=node('li');inline(lines[index++].replace(/^\s*([-*+] |\d+\. )/,''),item,0,math);list.append(item);}wrapper.append(list);continue;}
    if(line.startsWith('>')){const quote=node('blockquote');inline(line.replace(/^>\s?/,''),quote,0,math);wrapper.append(quote);index++;continue;}
    const paragraph=node('p');const start=index;while(index<lines.length&&lines[index].trim()&&!/^\s*```|^#{1,4} |^\s*([-*+] |\d+\. )/.test(lines[index])){if(paragraph.childNodes.length)paragraph.append(node('br'));inline(lines[index++],paragraph,0,math);}if(index===start)inline(lines[index++],paragraph,0,math);wrapper.append(paragraph);
  }return wrapper;}
function moreText(item,container){if(item.detail){const button=node('button','detail-link','展开全文');button.onclick=()=>openDetail(item.detail,'完整消息');container.append(button);}}
function stopMessageRead(reader){reader.controller?.abort();clearTimeout(reader.timer);state.messageReads.delete(reader.element);}
function stopMessageReads(){window.CodexFlowchart?.reset();for(const reader of state.messageReads.values())stopMessageRead(reader);}
function pauseMessageReads(){for(const reader of state.messageReads.values())reader.controller?.abort();}
function validMessageRead(reader){return state.messageReads.get(reader.element)===reader&&reader.element.isConnected&&
  reader.thread===state.threadId&&reader.instance===state.session?.instance&&
  (!state.view||reader.epoch===state.view.epoch)&&!state.retired;}
function queueMessageReads(){
  window.CodexFlowchart?.flush();
  if(state.messagePumpPending||!state.messageReads.size||state.retired||document.hidden)return;state.messagePumpPending=true;
  requestAnimationFrame(()=>{state.messagePumpPending=false;const bounds=$('conversation').getBoundingClientRect();
    for(const reader of state.messageReads.values()){
      if(!validMessageRead(reader)){stopMessageRead(reader);continue;}
      if(reader.busy||reader.blocked||reader.retryAt>Date.now()||state.messageReading>=2)continue;
      if(reader.status.getClientRects&&!reader.status.getClientRects().length)continue;
      const rect=reader.status.getBoundingClientRect();
      if(rect.top<=bounds.bottom+240&&rect.bottom>=bounds.top-240)loadMessageRead(reader);
    }
  });
}
async function loadMessageRead(reader){
  if(reader.busy||!validMessageRead(reader)||document.hidden)return;
  reader.busy=true;state.messageReading++;reader.controller=new AbortController();reader.hint.textContent='正在读取回复…';reader.retry.classList.add('hidden');
  try{const cursor=reader.next,data=await api('/api/view/'+reader.thread+'/detail?cursor='+encodeURIComponent(cursor),{signal:reader.controller.signal});
    if(!validMessageRead(reader)||reader.controller.signal.aborted)return;
    if(data.version!==reader.version||!Number.isInteger(data.offset)||data.offset<=reader.offset||
      typeof data.text!=='string'||data.text.length>20000||data.next&&data.next===cursor)throw Error('回复读取位置不一致，请重试');
    reader.text+=data.text;reader.offset=data.offset;reader.next=data.next;reader.failures=0;reader.retryAt=0;
    reader.content.replaceChildren(markdown(reader.text));
    if(!reader.next){reader.status.remove();state.messageReads.delete(reader.element);}
  }catch(error){if(!validMessageRead(reader)||reader.controller.signal.aborted)return;
    reader.hint.textContent='回复读取暂时中断，已保留当前内容。';reader.retry.classList.remove('hidden');reader.failures++;
    reader.needsRefresh=['message_changed','cursor_expired','detail_changed'].includes(error.code);
    reader.blocked=reader.needsRefresh||reader.failures>=3;reader.retry.textContent=reader.needsRefresh?'重新同步':'重试';
    if(reader.needsRefresh)scheduleRefresh();
    else if(!reader.blocked){const delay=Math.min(30000,1000*2**reader.failures);reader.retryAt=Date.now()+delay;reader.timer=setTimeout(queueMessageReads,delay);}
  }finally{reader.busy=false;state.messageReading--;queueMessageReads();}
}
function readMessageInline(item,message,content,text=item.text||''){
  if(!item.body?.next)return;
  const status=node('div','message-progress'),hint=node('span','field-hint','正在读取回复…'),retry=node('button','detail-link hidden','重试');
  status.setAttribute('role','status');status.append(hint,retry);message.append(status);
  const reader={element:message,content,status,hint,retry,thread:state.threadId,instance:state.session?.instance,
    epoch:state.view?.epoch,version:item.body.version,offset:item.body.offset,next:item.body.next,
    text,busy:false,blocked:false,failures:0,retryAt:0};
  state.messageReads.set(message,reader);
  retry.onclick=()=>{if(reader.needsRefresh){state.view=null;scheduleRefresh();return;}
    clearTimeout(reader.timer);reader.blocked=false;reader.failures=0;reader.retryAt=0;queueMessageReads();};
}
async function openDetail(token,title,onBack=null,review=null){const identity=state.threadId;let position=token;const previous=[];
  openModal(title,body=>{const meta=node('p','field-hint','内容分段读取，原始记录保留在电脑。'),content=node('pre','detail-text'),error=node('p','modal-error'),actions=node('div','detail-actions'),back=node('button','secondary-button','上一段'),next=node('button','primary-button','下一段'),retry=node('button','secondary-button','重试');let following=null,receipt=null,partial=false;const epoch=state.modalEpoch;
    if(onBack){const returnButton=node('button','text-button','‹ 返回执行记录');returnButton.onclick=onBack;body.append(returnButton);}
    body.append(meta,content,error,actions);actions.append(back,next,retry);retry.classList.add('hidden');
    const load=async()=>{back.disabled=true;next.disabled=true;retry.classList.add('hidden');error.textContent='';meta.textContent='正在读取这一段…';try{const data=await api('/api/view/'+identity+'/detail?cursor='+encodeURIComponent(position));if(epoch!==state.modalEpoch||identity!==state.threadId)return;content.textContent=data.text||'（本段无文本）';following=data.next;receipt=data.canAccept?data.reviewToken:null;meta.textContent=data.partial?'当前为历史摘要。接续会话后可读取完整执行内容。':'第 '+(previous.length+1)+' 段 · '+(following?'还有后续内容':'已到末尾');back.disabled=!previous.length;next.disabled=!following;next.textContent='下一段';
      partial=!!data.partial;if(partial&&!following){next.textContent='接续并读取完整内容';next.disabled=false;}
      if(review&&receipt){next.textContent='已完整阅读，返回审批';next.disabled=false;}
    }catch(failure){if(epoch===state.modalEpoch){error.textContent=failure.message;meta.textContent='读取暂时中断';retry.classList.remove('hidden');back.disabled=!previous.length;}}};
    back.onclick=()=>{if(previous.length){position=previous.pop();load();}};next.onclick=async()=>{if(partial&&!following){closeModal();await activate();return;}if(review&&receipt&&!following){state.reviewReceipts.set(review,receipt);closeModal();drawRequests(state.snapshot?.requests||[]);return;}if(following){previous.push(position);if(previous.length>100)previous.shift();position=following;load();}};retry.onclick=load;load();
  });
}
function openToolList(token){const identity=state.threadId;let position=token;const previous=[];
  openModal('执行记录',body=>{const list=node('div','tool-list'),error=node('p','modal-error'),actions=node('div','detail-actions'),back=node('button','secondary-button','上一页'),next=node('button','primary-button','下一页');list.append(node('p','field-hint','正在读取执行记录…'));body.append(list,error,actions);actions.append(back,next);let following=null;const epoch=state.modalEpoch;
    const load=async()=>{back.disabled=true;next.disabled=true;error.textContent='';try{const data=await api('/api/view/'+identity+'/detail?cursor='+encodeURIComponent(position));if(epoch!==state.modalEpoch||identity!==state.threadId)return;following=data.next;list.replaceChildren();body.setAttribute('aria-label','共 '+data.total+' 条执行记录');for(const entry of data.entries){const button=node('button','tool-list-row'),label=node('span','',entry.title),hint=node('small','',entry.status==='inProgress'?'进行中':'查看详情 ›');button.append(label,hint);button.onclick=()=>openDetail(entry.detail,entry.title,()=>openToolList(position));list.append(button);}back.disabled=!previous.length;next.disabled=!following;
    }catch(failure){if(epoch===state.modalEpoch){error.textContent=failure.message;next.textContent='重试';next.disabled=false;following=null;}}};back.onclick=()=>{if(previous.length){position=previous.pop();load();}};next.onclick=()=>{if(following){previous.push(position);position=following;}load();};load();
  });
}
function addMessageTime(message, value){
  if(!value||!Number.isFinite(value.at))return;
  const stamp=new Date(value.at);
  if(Number.isNaN(stamp.getTime()))return;
  const prefix={turnStart:'本轮开始 · ',turnEnd:'本轮结束 · '}[value.source]||'';
  const date=stamp.toLocaleString('zh-CN',{year:'numeric',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});
  const time=node('time','message-time',prefix+date);
  time.dateTime=stamp.toISOString();time.title=prefix+stamp.toLocaleString('zh-CN',{hour12:false});
  message.append(time);
}
function renderDelegatedMessage(item) {
  const text = item.content?.[0]?.text || '';
  const message = node('div', 'message user delegated-message');
  const source = item.delegation.sourceThreadId;
  const linked = source && source !== state.threadId && state.threads.some(thread => thread.id === source);
  const label = node(linked ? 'button' : 'span', 'delegation-source', '由 ChatGPT 从另一个聊天发送');
  if (linked) {
    label.type = 'button';
    label.title = '打开来源会话';
    label.onclick = () => selectThread(source);
  }
  const bubble = node('div', 'user-bubble delegated-bubble'), content = node('div');
  content.append(markdown(text));
  bubble.append(content);
  message.append(label, bubble);
  readMessageInline(item, message, content, text);
  if (item.delegation.partial) message.append(node('span', 'field-hint', '历史记录只提供了部分正文'));
  addMessageTime(message, item.time);
  return message;
}
function renderItem(item){const type=item.type||item.kind;
  if(type==='userMessage'){
    if (item.delegation) return renderDelegatedMessage(item);
    const message=node('div','message user'),bubble=node('div','user-bubble');
    for(const content of item.content||[]){
      if(content.type==='text')bubble.append(document.createTextNode(content.text||''));
      else if(content.type==='localImage')bubble.append(image(content.path,'附件图片'));
      else if(content.type==='image')bubble.append(image(content.url||content.image_url,'附件图片'));
    }
    if(item.references?.length){
      const refs=node('div','message-references');
      for(const reference of item.references){
        if(reference.type==='chatReference'){
          const local=referenceHost(reference)==='local';
          const label='@ '+reference.title+(local?'':' · '+(reference.hostLabel||reference.hostId));
          const chat=node(local?'button':'span','message-reference',label);
          if(local)chat.onclick=()=>selectThread(reference.threadId);
          refs.append(chat);
        }else{
          const url=mediaUrl(reference.path);
          if(url)refs.append(downloadLink(url,reference.name,'文件 · '+reference.name));
        }
      }
      bubble.append(refs);
    }
    moreText(item,bubble);message.append(bubble);addMessageTime(message,item.time);return message;
  }
  if(type==='agentMessage'||type==='message'){const message=node('div','message assistant'),label=node('div','assistant-label'),icon=node('img'),content=node('div','assistant-content');icon.src='/icon.svg';icon.alt='';label.append(icon,document.createTextNode('CODEX'));content.append(markdown(item.text||''));message.append(label,content);readMessageInline(item,message,content);for(const file of item.files||[])message.append(fileCard(file));addMessageTime(message,item.time);return message;}
  if(type==='questionHistory'){
    if(!item.completed)return node('span','hidden');
    const card=node('div','question-history', 'Codex 提问');
    for(const question of item.questions||[])card.append(node('p','',question));
    return card;
  }
  if(type==='activityGroup'){const button=node('button','activity-group'),summary=node('span','activity-title'),counts=node('span','activity-count');const names={reasoning:'思考',commandExecution:'命令',fileChange:'修改',mcpToolCall:'工具',webSearch:'搜索'};summary.textContent=item.title||'执行记录';counts.textContent=Object.entries(item.counts||{}).map(([key,count])=>(names[key]||'记录')+' '+count).join(' · ');button.append(node('span','activity-marker',item.status==='inProgress'?'◌':'✓'),summary,counts,node('span','', '›'));button.onclick=()=>openToolList(item.detail);return button;}
  if(type==='imageView'){const container=node('div','message assistant');container.append(image(item.path,'查看的图片'));return container;}
  if(type==='error')return node('p','turn-error',item.text);
  const details=node('details','tool-card'),summary=node('summary');let title='工具执行',output='';
  if(type==='reasoning'){title='思考过程';output=[...(item.summary||[]),...(item.content||[])].map(value=>typeof value==='string'?value:JSON.stringify(value)).join('\n');}
  else if(type==='commandExecution'){title=item.command?String(item.command).split('\n')[0].slice(0,100):'执行命令';output=(item.command||'')+'\n\n'+(item.aggregatedOutput||'');}
  else if(type==='fileChange'){title='文件修改';output=JSON.stringify(item.changes||[],null,2);}
  else if(type==='mcpToolCall'){title=(item.server?item.server+' · ':'')+(item.tool||'调用工具');output=JSON.stringify({arguments:item.arguments,result:item.result,error:item.error},null,2);}
  else if(type==='webSearch'){title='搜索网页';output=item.query||JSON.stringify(item.action||{});}
  else if(type==='plan'){title='工作计划';output=item.text||'';}
  else if(type==='contextCompaction'){title='整理会话上下文';output='Codex 正在整理较长的会话上下文。';}
  else{title=item.tool||item.name||'执行过程';output=item.output?typeof item.output==='string'?item.output:JSON.stringify(item.output,null,2):JSON.stringify(item,null,2);}
  summary.append(document.createTextNode(title));if(item.status)summary.append(node('span','tool-state',({inProgress:'进行中',completed:'已完成',failed:'失败',declined:'已拒绝'})[item.status]||item.status));details.append(summary,node('pre','',output));return details;}
function workDurationLabel(milliseconds){
  if(!Number.isFinite(milliseconds)||milliseconds<0)return '';
  const seconds=Math.floor(milliseconds/1000);
  if(!seconds)return '不到 1 秒';
  const hours=Math.floor(seconds/3600),minutes=Math.floor(seconds/60)%60,rest=seconds%60;
  return [hours&&hours+' 小时',minutes&&minutes+' 分',rest&&rest+' 秒'].filter(Boolean).join(' ');
}
function discardTurn(element){
  for(const reader of state.messageReads.values()){
    if(element.contains(reader.element))stopMessageRead(reader);
  }
  element.remove();
}
function renderTurn(turn, records){
  const key=String(turn.id||'pending'),old=records.get(key);
  if(old&&(old.turn===turn||JSON.stringify(old.turn)===JSON.stringify(turn))){
    old.turn=turn;
    return old.element;
  }
  const element=node('section','turn');
  element.dataset.turn=key;
  for(const item of turn.items||[])element.append(renderItem(item));
  if(turn.error)element.append(node('div','turn-error',typeof turn.error==='string'?turn.error:turn.error.message||'本轮任务未能完成，请检查后再继续。'));
  if(turn.status==='interrupted')element.append(node('div','field-hint','这一轮已停止。'));
  if(old){
    const open=Array.from(old.element.querySelectorAll('details'),detail=>detail.open);
    element.querySelectorAll('details').forEach((detail,index)=>detail.open=!!open[index]);
    discardTurn(old.element);
  }
  records.set(key,{turn,element});
  return element;
}
function forgetTurns(records, keep){
  for(const [id,value] of records){
    if(!keep.has(value.element)){discardTurn(value.element);records.delete(id);}
  }
}
function orderChildren(container, elements){
  elements.forEach((element,index)=>{
    if(container.children[index]!==element)container.insertBefore(element,container.children[index]||null);
  });
}
function showWorkContents(section){
  const elements=section.element.open?section.rows.map(turn=>renderTurn(turn,section.records)):[];
  forgetTurns(section.records,new Set(elements));
  orderChildren(section.content,elements);
}
function renderWork(work, rows){
  let section=state.workSections.get(work.id);
  if(!section){
    const element=node('details','turn-work'),summary=node('summary'),content=node('div','work-content');
    element.dataset.work=work.id;
    element.append(summary,content);
    section={element,summary,content,records:new Map()};
    state.workSections.set(work.id,section);
    element.ontoggle=()=>{
      if(state.workSections.get(work.id)!==section)return;
      showWorkContents(section);
      queueMessageReads();
    };
  }
  section.rows=rows;
  if(section.finished!==work.finished){
    section.finished=work.finished;
    section.element.open=!work.finished;
  }
  const duration=workDurationLabel(work.durationMs);
  const label=duration?'用时 '+duration:'工作过程';
  if(section.summary.textContent!==label)section.summary.textContent=label;
  showWorkContents(section);
  return section.element;
}
function drawTimeline(turns){
  const blocks=[];
  for(const turn of turns){
    const last=blocks[blocks.length-1];
    if(turn.work&&last?.work?.id===turn.work.id){
      last.rows.push(turn);
      if(turn.work.finished)last.work=turn.work;
    }else blocks.push(turn.work?{work:turn.work,rows:[turn]}:{turn});
  }
  const elements=blocks.map(block=>block.work?renderWork(block.work,block.rows):renderTurn(block.turn,state.rendered));
  const keep=new Set(elements);
  forgetTurns(state.rendered,keep);
  for(const [id,section] of state.workSections){
    if(!keep.has(section.element)){
      forgetTurns(section.records,keep);
      section.element.remove();
      state.workSections.delete(id);
    }
  }
  orderChildren($('timeline'),elements);
}
function drawSnapshot(initial){const snapshot=state.snapshot;if(!snapshot)return;const follow=initial||(!state.readingHistory&&nearBottom());
  $('thread-title').textContent=snapshot.title;$('thread-path').textContent=snapshot.cwd||state.host?.label||'';
  $('model-label').textContent=snapshot.model||'模型设置';$('footer-model').textContent=[snapshot.model,snapshot.effort].filter(Boolean).join(' · ')||'Codex';show('open-settings',snapshot.live&&!!snapshot.model);updateHistoryHint();
  $('conversation').classList.toggle('reading-history', state.readingHistory);
  drawTimeline(snapshot.turns||[]);
  drawRequests(snapshot.requests||[],snapshot.waiting,snapshot.requestCount);show('activation',!!snapshot.needsActivation);updateComposer();
  const thread=state.threads.find(value=>value.id===snapshot.id);if(thread){thread.title=snapshot.title;thread.status=snapshot.runtime;thread.waiting=snapshot.waiting;}drawThreads();if(follow)requestAnimationFrame(()=>{if(state.snapshot===snapshot&&!state.readingHistory&&!state.historyRead)scrollToLatest();});else show('jump-latest',true);
  if(!state.uncertain)notice('');queueMessageReads();}
function desktopRequestButton(thread){
  const button=node('button','secondary-button','在电脑端打开');
  button.onclick=()=>{if(state.threadId===thread)activate();};
  return button;
}
function renderQuestionCard(card, request, thread){
  const fields=node('div','question-fields');
  const status=node('p','field-hint');
  status.setAttribute('role','status');
  const optional=request.method==='codex/asyncQuestion';
  card.append(node('div','request-heading',optional?'Codex 有个问题':'Codex 等你回答'),status,fields);
  function showForm(form){
    fields.replaceChildren();
    status.textContent=form.message||'';
    const controls=[];
    for(const [index,question] of (form.questions||[]).entries()){
      const group=node('fieldset','question');
      group.append(node('legend','',question.header||'问题 '+(index+1)),node('p','question-prompt',question.question));
      const radios=[];
      const options=question.options||[];
      for(const option of options){
        const label=node('label','question-option');
        const content=node('span','');
        content.append(node('strong','',option.label));
        if(option.description)content.append(node('small','',option.description));
        if(form.canAnswer){
          const radio=node('input');radio.type='radio';radio.name='question-'+request.token+'-'+index;radio.value=option.label;
          label.append(radio);radios.push(radio);
        }
        label.append(content);group.append(label);
      }
      let input=null;
      if(form.canAnswer&&(!options.length||question.isOther)){
        input=node(question.isSecret?'input':'textarea');
        if(question.isSecret)input.type='password';
        else input.rows=2;
        input.autocomplete='off';input.maxLength=20000;
        input.placeholder=options.length?'其他回答':'输入回答';
        input.setAttribute('aria-label',question.header||'回答问题 '+(index+1));group.append(input);
        for(const radio of radios)radio.onchange=()=>{input.value='';};
        input.oninput=()=>{for(const radio of radios)radio.checked=false;};
      }
      controls.push({question,radios,input});fields.append(group);
    }
    if(!form.canAnswer){
      fields.append(node('p','field-hint','请在电脑端原生 App 完成这项提问。'),desktopRequestButton(thread));
      return;
    }
    const buttons=node('div','request-buttons');
    const submit=node('button','primary-button','提交回答');
    const skip=form.canSkip?node('button','secondary-button','跳过'):null;
    async function resolveQuestion(response, message){
      if(state.threadId!==thread||!card.isConnected)return;
      submit.disabled=true;
      if(skip)skip.disabled=true;
      const result=await mutate({kind:'answer',threadId:thread,requestToken:request.token,...response});
      if(result){status.textContent=message;return;}
      submit.disabled=false;
      if(skip)skip.disabled=false;
    }
    submit.onclick=()=>{
      const answers=Object.create(null);
      for(const field of controls){
        const custom=field.input?.value;
        const answer=custom?.trim()?custom:field.radios.find(radio=>radio.checked)?.value;
        if(!answer){toast('请完整回答当前问题');return;}
        answers[field.question.id]=[answer];
      }
      return resolveQuestion({answers},'回答已提交');
    };
    buttons.append(submit);
    if(skip){
      skip.onclick=()=>resolveQuestion({decision:'skip'},'已跳过');
      buttons.append(skip);
    }
    fields.append(buttons);
  }
  if(request.questionForm){showForm(request.questionForm);return;}
  async function loadQuestions(){
    fields.replaceChildren();
    status.textContent='正在读取完整问题…';
    const questions=[];
    let cursor=request.questionCursor, canAnswer=request.canAnswer, canSkip=request.canSkip, message='';
    try{
      while(cursor&&questions.length<16){
        const data=await api('/api/view/'+thread+'/detail?cursor='+encodeURIComponent(cursor));
        if(state.threadId!==thread||!card.isConnected||state.retired)return;
        questions.push(data.question);canAnswer=data.canAnswer;canSkip=data.canSkip;message=data.message;cursor=data.next;
      }
      showForm({questions,canAnswer:!cursor&&canAnswer,canSkip:!cursor&&canSkip,message});
    }catch(error){
      if(state.threadId!==thread||!card.isConnected)return;
      if(error.code==='request_changed'){status.textContent=error.message;scheduleRefresh(0);return;}
      status.textContent=error.message;
      const retry=node('button','secondary-button','重试读取');
      retry.onclick=loadQuestions;
      fields.append(retry,desktopRequestButton(thread));
    }
  }
  if(request.questionCursor)loadQuestions();
}
function renderRequestCard(request, thread){
  const card=node('section','request-card');
  if(request.type==='question'||request.questionForm){renderQuestionCard(card,request,thread);return card;}
  if(request.waiting){
    const waitingOnQuestion=request.waiting==='question';
    card.append(node('div','request-heading',waitingOnQuestion?'Codex 等你回答':'需要你确认'),
      node('p','',waitingOnQuestion?'请在电脑端查看当前问题。':'请在电脑端查看待处理请求。'),
      desktopRequestButton(thread));
    return card;
  }
  const command=request.method==='item/commandExecution/requestApproval',file=request.method==='item/fileChange/requestApproval';
  card.append(node('div','request-heading',command?'需要确认 · 执行命令':file?'需要确认 · 文件修改':'需要你在电脑端确认'));
  if(request.reason)card.append(node('p','',request.reason));
  if(request.command)card.append(node('pre','',request.command));
  if(request.cwd)card.append(node('p','',request.cwd));
  if(request.changes)card.append(node('pre','',JSON.stringify(request.changes,null,2)));
  if(request.extra&&Object.keys(request.extra).length)card.append(node('pre','',JSON.stringify(request.extra,null,2)));
  const buttons=node('div','request-buttons');
  const receipt=state.reviewReceipts.get(request.token);
  if(request.reviewRequired){
    const review=node('button','secondary-button',receipt?'重新查看完整请求':'查看完整请求');
    review.onclick=()=>openDetail(request.detail,'完整审批内容',null,request.token);buttons.append(review);
    card.append(node('p','field-hint','请先完整查看操作内容，再决定是否批准。'));
  }
  if(command||file){
    for(const [decision,label,style] of [['accept','允许一次','primary-button'],['decline','拒绝','secondary-button'],['cancel','取消','secondary-button']]){
      if(decision==='accept'&&!request.canAccept&&!receipt)continue;
      if(request.availableDecisions&&!request.availableDecisions.includes(decision))continue;
      const button=node('button',style,label);
      button.onclick=()=>mutate({kind:'answer',threadId:thread,requestToken:request.token,decision,
        ...(decision==='accept'&&receipt?{reviewToken:receipt}:{})});buttons.append(button);
    }
  }else{
    card.append(node('p','','请在电脑端原生 App 查看并处理这项请求。'));
    buttons.append(desktopRequestButton(thread));
  }
  card.append(buttons);
  return card;
}
function drawRequests(requests, waiting=state.snapshot?.waiting, count=state.snapshot?.requestCount||0){
  const shown=requests.slice();
  if(!shown.length&&waiting)shown.push({token:'waiting',waiting});
  if(count>requests.length&&requests.length)shown.push({token:'overflow',waiting:'desktop'});
  const container=$('requests');
  const active=new Set(shown.map(request=>request.token));
  for(const token of state.reviewReceipts.keys())if(!active.has(token))state.reviewReceipts.delete(token);
  for(const [token,entry] of state.requestCards){
    if(!active.has(token)){entry.card.remove();state.requestCards.delete(token);}
  }
  for(const [index,request] of shown.entries()){
    const signature=JSON.stringify([request,state.reviewReceipts.get(request.token)]);
    const previous=state.requestCards.get(request.token);
    let card=previous?.card;
    if(signature!==previous?.signature){
      card=renderRequestCard(request,state.threadId);
      if(previous)previous.card.replaceWith(card);
      state.requestCards.set(request.token,{signature,card});
    }
    const current=container.children[index];
    if(current!==card)container.insertBefore(card,current||null);
  }
}
function resizeMessage(){const input=$('message');input.style.height='auto';input.style.height=Math.min(input.scrollHeight,150)+'px';updateComposer();}
function updateComposer(){
  const snapshot=state.snapshot;
  const text=$('message').value;
  const active=!!snapshot?.activeTurnId;
  const requests=snapshot?.requests||[];
  const waiting=!!(snapshot?.waiting||requests.some(request=>request.method!=='codex/asyncQuestion'));
  const waitingOnQuestion=snapshot?.waiting==='question'||
    requests.some(request=>request.type==='question'&&request.method!=='codex/asyncQuestion');
  const hasFiles=state.images.length||state.projectFiles.length||state.uploadedFiles.length;
  const hasDraft=!!(text.trim()||hasFiles);
  const stop=active&&!hasDraft&&!state.references.length;
  $('send').disabled=state.initializing||!state.nativeReady||state.retired||state.busy||state.uploading||
    !state.workspaceReady||state.workspaceReadOnly||
    state.readFailed||!!state.uncertain||!snapshot?.live||snapshot?.transitioning||waiting||(!hasDraft&&!stop);
  $('send').classList.toggle('stop',stop);$('send').textContent=stop?'■':'↑';
  $('send').setAttribute('aria-label',stop?'停止当前任务':active?'补充指令':'发送消息');
  show('run-indicator',active||state.uploading);
  $('run-label').textContent=state.uploading?'正在上传附件…':state.busy?'正在发送…':'Codex 正在处理';
  show('pending-requests',waiting||requests.length>0);
  $('pending-requests').textContent=waitingOnQuestion?'Codex 等你回答 · 查看问题':
    waiting?'有请求待处理 · 查看':'Codex 有个问题 · 查看';
  $('message').placeholder=state.workspaceReadOnly?'此主机当前开放会话阅读':!state.workspaceReady?'正在等待此主机连接…':
    !state.threadId?'选择一个会话，或新建一件工作…':!snapshot?.live?'接续此会话后即可输入消息…':
    waiting?'可以先写下草稿，处理请求后再发送…':active?'补充指令，继续推进当前工作…':'输入消息，接续电脑上的工作…';
  $('add-image').disabled=state.busy||state.uploading||!snapshot?.live||!state.workspaceReady||state.workspaceReadOnly;
  $('open-mentions').disabled=!snapshot?.live||!state.workspaceReady||state.workspaceReadOnly;
  $('open-project-files').disabled=!state.threadId||!state.workspaceReady||state.workspaceReadOnly;
}
async function mutate(payload, onSuccess=null){if(state.busy)return;if(state.workspaceReadOnly){toast('此主机当前开放会话阅读');return;}if(state.initializing||!state.nativeReady||state.retired||!state.workspaceReady){notice('页面正在同步，请连接完成后再操作');return;}if(state.uncertain){notice('请先查询上一操作的结果，避免重复发送。',true);return;}state.busy=true;updateComposer();const sent={...payload,actionId:uuid()};let record=null;
  try{record=await rememberAction(sent);if(state.retired){forgetAction();return null;}const result=await api('/api/action',{method:'POST',body:JSON.stringify(sent)});state.uncertain=null;forgetAction();notice('');if(onSuccess)onSuccess(result);scheduleRefresh();return result;}
  catch(error){if(!error.status||['delivery_uncertain','action_pending','action_uncertain','native_disconnected','native_response_changed','native_rejected'].includes(error.code)){state.uncertain={sent:{actionId:sent.actionId,kind:sent.kind,threadId:sent.threadId},onSuccess,record};notice('操作结果尚未确认。请先检查会话状态，避免重复操作。',true);}else{forgetAction();notice(error.message);toast(error.message);}scheduleRefresh();return null;}
  finally{state.busy=false;updateComposer();}}
async function checkAction(){if(!state.uncertain)return;const uncertain=state.uncertain;try{const result=await api('/api/action/'+encodeURIComponent(uncertain.sent.actionId));if(state.uncertain!==uncertain)return;if(result.state==='done'){state.uncertain=null;forgetAction();if(result.result.httpStatus<400){notice('操作已在电脑端确认。');if(uncertain.onSuccess)uncertain.onSuccess(result.result.data);else await recoverAcknowledged(uncertain.record,result.result.data);}else notice(result.result.data.message||'原生 App 未接受此操作。');scheduleRefresh();}
    else if(result.state==='pending')notice('电脑端仍在处理此操作，请稍后再查询。',true);
    else{notice('投递结果仍无法确认。请在电脑端核对，这条操作记录和草稿会继续保留。',true);}}
  catch(error){toast(error.message);}finally{updateComposer();}}
async function sendMessage(){
  if(state.ime||state.imeGuard||$('send').disabled)return;
  const snapshot=state.snapshot;
  if(!snapshot?.live)return;
  const text=$('message').value;
  if(snapshot.activeTurnId&&!text.trim()&&!state.images.length&&!state.projectFiles.length&&!state.uploadedFiles.length&&!state.references.length){
    await mutate({kind:'interrupt',threadId:state.threadId,expectedTurnId:snapshot.activeTurnId});
    return;
  }
  if(typeof closeMention==='function')closeMention();
  const thread=state.threadId;
  const attachments=state.images.map(value=>value.id);
  const references=state.references.map(value=>referenceHost(value)==='local'?value.id:
    {hostId:value.hostId,threadId:value.id});
  const projectFiles=state.projectFiles.map(value=>value.path);
  const uploadedFiles=state.uploadedFiles.map(({id,name})=>({id,name}));
  const uploadedIds=new Set(uploadedFiles.map(file=>file.id));
  await mutate({kind:'send',threadId:thread,expectedTurnId:snapshot.activeTurnId||null,text,attachments,references,projectFiles,uploadedFiles},()=>{
    if(state.threadId!==thread){
      try{
        const key=draftKey(thread),draft=JSON.parse(localStorage.getItem(key)||'{}');
        if(draft.text===text)draft.text='';
        draft.images=(draft.images||[]).filter(value=>!attachments.includes(value.id));
        draft.references=remainingReferences(draft.references,references);
        draft.projectFiles=(draft.projectFiles||[]).filter(value=>!projectFiles.includes(value.path));
        draft.uploadedFiles=(draft.uploadedFiles||[]).filter(value=>!uploadedIds.has(value.id));
        localStorage.setItem(key,JSON.stringify(draft));
      }catch(error){}
      return;
    }
    if($('message').value===text)$('message').value='';
    state.images=state.images.filter(value=>!attachments.includes(value.id));
    state.references=remainingReferences(state.references,references);
    state.projectFiles=state.projectFiles.filter(value=>!projectFiles.includes(value.path));
    state.uploadedFiles=state.uploadedFiles.filter(value=>!uploadedIds.has(value.id));
    saveDraft();drawImages();resizeMessage();
  });
}
async function activate(){if(!state.threadId)return;await mutate({kind:'activate',threadId:state.threadId},()=>{notice('正在接续电脑端会话…');});await refreshSnapshot(true);}
function drawImages(){
  const tray=$('draft-images');tray.replaceChildren();
  for(const value of state.images){
    const wrapper=node('div','draft-image'),img=node('img');
    img.src=hostPath('/api/media?upload='+encodeURIComponent(value.id)+'&preview=1');img.alt=value.name||'待发送图片';
    const remove=node('button','','×');remove.setAttribute('aria-label','移除图片 '+img.alt);
    remove.onclick=()=>{state.images=state.images.filter(image=>image.id!==value.id);saveDraft();drawImages();updateComposer();};
    wrapper.append(img,remove);tray.append(wrapper);
  }
  for(const [field, prefix] of [['references','@'],['projectFiles','文件'],['uploadedFiles','文件']]){
    for(const value of state[field]){
      const name=(value.title||value.name)+(field==='references'&&referenceHost(value)!=='local'?
        ' · '+(value.hostLabel||value.hostId):'');
      const chip=node('div','draft-chip');
      chip.title=name;
      const label=node('span','',prefix+' '+name);
      const remove=node('button','','×');remove.setAttribute('aria-label','移除 '+name);
      remove.onclick=()=>{state[field]=state[field].filter(item=>item!==value);saveDraft();drawImages();updateComposer();};
      chip.append(label,remove);tray.append(chip);
    }
  }
}
function uploadImages(files){
  $('image-input').value='';
  return uploadAttachments(files,true);
}
function imageAttachment(file){
  const type=file.type;
  return ['image/png','image/jpeg','image/webp'].includes(type)||
    ((!type||type==='application/octet-stream')&&/\.(png|jpe?g|webp)$/i.test(file.name));
}
async function uploadAttachments(files,imagesOnly=false){
  if(!files.length||state.busy||state.uploading||state.retired||!state.workspaceReady||state.workspaceReadOnly)return;
  if(!state.snapshot?.live){toast('先打开可以继续发送消息的会话');return;}
  const originalThread=state.threadId;
  state.uploading=true;updateComposer();
  try{
    for(const file of files){
      if(state.retired||state.threadId!==originalThread)break;
      const isImage=imageAttachment(file)||(imagesOnly&&(!file.type||file.type==='application/octet-stream'));
      const field=isImage?'images':'uploadedFiles',limit=isImage?4:8-state.projectFiles.length;
      if(imagesOnly&&!isImage){toast('支持 PNG、JPEG 和 WebP 图片');continue;}
      if(state[field].length>=limit){toast(isImage?'每条消息最多 4 张图片':'每条消息最多附加 8 个文件');continue;}
      if(file.size>(isImage?8:12)*1024*1024){
        toast(isImage?'每张图片最多 8 MiB':'每个附件最多 12 MiB');continue;
      }
      try{
        let uploaded;
        if(isImage){
          const data=await new Promise((resolve,reject)=>{
            const reader=new FileReader();
            reader.onload=()=>resolve(String(reader.result).split(',')[1]);
            reader.onerror=reject;reader.readAsDataURL(file);
          });
          if(state.retired||state.threadId!==originalThread)break;
          uploaded=await api('/api/upload',{method:'POST',body:JSON.stringify({name:file.name||'粘贴图片',data})});
        }else{
          uploaded=await api('/api/upload-file',{method:'POST',body:file,timeoutMs:600000,
            headers:{'Content-Type':'application/octet-stream','X-File-Name':encodeURIComponent(file.name)}});
        }
        if(state.retired)break;
        if(state.threadId!==originalThread){
          const key=draftKey(originalThread);
          const draft=JSON.parse(localStorage.getItem(key)||'{}');
          const draftLimit=isImage?4:Math.max(0,8-(draft.projectFiles||[]).length);
          draft[field]=[...(draft[field]||[]),uploaded].slice(0,draftLimit);
          localStorage.setItem(key,JSON.stringify(draft));
          break;
        }
        state[field].push(uploaded);saveDraft();drawImages();
      }catch(error){
        toast(error.code==='delivery_uncertain'?'附件传输未完成，请重新添加':error.message||'附件上传失败');
      }
    }
  }finally{state.uploading=false;updateComposer();}
}
function clipboardImageFiles(clipboard){
  const files=Array.from(clipboard?.files||[]).filter(file=>file.type.startsWith('image/'));
  if(files.length)return files;
  return Array.from(clipboard?.items||[]).filter(item=>item.kind==='file'&&item.type.startsWith('image/'))
    .map(item=>item.getAsFile()).filter(Boolean);
}
function openModal(title,build){
  state.previewAbort?.abort();state.previewAbort=null;state.modalEpoch++;
  state.previewTrigger=null;
  $('modal-title').textContent=title;
  const close=$('close-modal');
  close.textContent='×';
  close.setAttribute('aria-label','关闭');
  const body=$('modal-body');
  body.replaceChildren();
  $('modal').classList.remove('file-modal','image-modal','pdf-modal','text-modal','html-modal');
  build(body);
  show('modal',true);
}
function closeModal(){
  state.previewAbort?.abort();state.previewAbort=null;state.modalEpoch++;
  show('modal',false);
  $('modal-body').replaceChildren();
  if(state.previewTrigger?.isConnected)state.previewTrigger.focus({preventScroll:true});
  state.previewTrigger=null;
}
function field(label, element, hint){element.setAttribute('aria-label',label);const wrapper=node('label','field');wrapper.append(document.createTextNode(label),element);if(hint)wrapper.append(node('span','field-hint',hint));return wrapper;}
function openCreatedChat(threadId, projectId){
  if(typeof revealSidebarProject==='function')revealSidebarProject(projectId);
  loadThreads();
  selectThread(threadId);
}
async function newChat(preferredId=''){
  if(state.workspaceReadOnly||!state.workspaceReady){toast(state.workspaceReadOnly?'此主机当前开放会话阅读':'此主机正在连接');return;}
  sidebar(false);
  openModal('新建会话',body=>body.append(node('p','field-hint','正在读取电脑端项目…')));
  const epoch=state.modalEpoch;
  const body=$('modal-body');
  const showRetry=message=>{
    const retry=node('button','secondary-button','重新读取项目');
    retry.onclick=()=>newChat(preferredId);
    body.replaceChildren(node('p','field-hint',message),retry);
  };
  let projects;
  try{projects=await loadWorkspaceProjects();}
  catch(error){
    if(epoch===state.modalEpoch)showRetry(error.message);
    return;
  }
  if(epoch!==state.modalEpoch)return;
  if(!projects.length){
    showRetry('电脑端暂无可用项目。请先在原生 Codex App 中添加项目。');
    return;
  }
  const form=node('form'),choice=node('select'),path=node('span','project-selection-path field-hint');
  const prompt=node('textarea'),error=node('div','modal-error');
  const submit=node('button','primary-button','开始会话'),cancel=node('button','secondary-button','取消');
  const options=new Map(projects.map(project=>[project.projectId,project]));
  const names=projects.map(project=>project.label||basename(project.path));
  const placeholder=node('option','','选择项目');
  placeholder.value='';
  placeholder.disabled=true;
  choice.required=true;
  choice.append(placeholder);
  for(const [index,project] of projects.entries()){
    const name=names[index];
    const label=names.indexOf(name)!==names.lastIndexOf(name)?name+' · '+project.path:name;
    const option=node('option','',label);
    option.value=project.projectId;
    choice.append(option);
  }
  choice.value=options.has(preferredId)?preferredId:(!preferredId&&projects.length===1?projects[0].projectId:'');
  const updateChoice=()=>{
    path.textContent=options.get(choice.value)?.path||'';
    path.hidden=!path.textContent;
    submit.disabled=!choice.value;
  };
  choice.onchange=()=>{error.textContent='';updateChoice();};
  prompt.placeholder='你想让 Codex 做些什么？';
  prompt.required=true;
  prompt.maxLength=200000;
  submit.type='submit';
  cancel.type='button';
  cancel.onclick=closeModal;
  error.setAttribute('role','status');
  if(preferredId&&!options.has(preferredId))error.textContent='原项目已不可用，请重新选择。';
  const destination=field('创建到项目',choice);
  destination.append(path);
  const actions=node('div','modal-actions');
  actions.append(cancel,submit);
  form.append(destination,field('第一条消息',prompt),error,actions);
  form.onsubmit=async event=>{
    event.preventDefault();
    const projectId=choice.value;
    if(!options.has(projectId))return;
    if(!prompt.value.trim()){error.textContent='请填写第一条消息。';return;}
    choice.disabled=true;
    submit.disabled=true;
    error.textContent='';
    const result=await mutate({kind:'new',projectId,text:prompt.value},value=>{
      if(epoch===state.modalEpoch)closeModal();
      openCreatedChat(value.threadId,projectId);
    });
    if(!result&&epoch===state.modalEpoch){
      choice.disabled=false;
      updateChoice();
      error.textContent=$('notice').textContent||'未能建立会话，请检查电脑端状态。';
    }
  };
  updateChoice();
  body.replaceChildren(form);
}
async function settings(){if(!state.snapshot?.live)return;let models=state.models;try{const data=await api('/api/projects');state.models=data.models||[];models=state.models;}catch(error){}
  openModal('会话设置',body=>{const baseline={model:state.snapshot.model,effort:state.snapshot.effort};const form=node('form'),model=node('select'),effort=node('select');const available=models.slice();if(!available.some(value=>value.id===state.snapshot.model))available.unshift({id:state.snapshot.model,name:state.snapshot.model});for(const value of available){const option=node('option','',value.name||value.id);option.value=value.id;option.selected=value.id===state.snapshot.model;model.append(option);}
    const labels={none:'关闭思考',minimal:'最低',low:'较轻',medium:'适中',high:'深入',xhigh:'更深入',max:'最高',ultra:'Ultra'};const drawEfforts=()=>{const selected=effort.value||state.snapshot.effort;effort.replaceChildren();const levels=available.find(value=>value.id===model.value)?.efforts||[];const values=levels.length?levels.map(value=>typeof value==='string'?value:value.effort):Object.keys(labels);for(const value of values){const option=node('option','',labels[value]||value);option.value=value;option.selected=value===selected;effort.append(option);}};model.onchange=drawEfforts;drawEfforts();
    form.append(field('模型',model),field('思考强度',effort,'修改会同步到电脑端，后续消息将使用所选设置。'));const error=node('div','modal-error'),actions=node('div','modal-actions'),apply=node('button','primary-button','保存设置');apply.type='submit';actions.append(apply);form.append(error,actions);form.onsubmit=async event=>{event.preventDefault();apply.disabled=true;const result=await mutate({kind:'settings',threadId:state.threadId,model:model.value,effort:effort.value,expectedModel:baseline.model,expectedEffort:baseline.effort},()=>{closeModal();toast('会话设置已更新');});if(!result){apply.disabled=false;error.textContent=$('notice').textContent;}};body.append(form);});}
async function refreshStatus(){try{const data=await api('/api/status');state.connection=data.connected;
  if(!state.workspaceHost){$('connection-dot').classList.toggle('offline',!data.connected);$('connection-label').textContent=data.connected?'私人通道 · 已连接':'正在等待电脑端';}
  if(!data.connected)notice(data.message||'电脑端连接恢复中');}catch(error){if(!state.workspaceHost){$('connection-label').textContent='连接恢复中';$('connection-dot').classList.add('offline');}}}
function connectEvents(){state.eventSource?.close();const source=new EventSource(hostPath('/api/events'));state.eventSource=source;
  source.onmessage=event=>{try{const data=JSON.parse(event.data);if(data.type==='thread'&&data.threadId===state.threadId)scheduleRefresh();if(['catalog','reset'].includes(data.type)){loadThreads();scheduleRefresh();}if(data.type==='status'){refreshStatus();scheduleRefresh();}}catch(error){}};
  source.onopen=()=>{refreshStatus();scheduleRefresh();};source.onerror=()=>{if(!state.workspaceHost){$('connection-label').textContent='连接恢复中';$('connection-dot').classList.add('offline');}};}
window.codexGoBack=()=>{if(!$('modal').classList.contains('hidden')){closeModal();return true;}if($('sidebar').classList.contains('open')){sidebar(false);return true;}return false;};
document.addEventListener('keydown',event=>{
  const modal=$('modal');
  if(event.key==='Escape'&&modal.classList.contains('file-modal')&&!modal.classList.contains('hidden')){
    event.preventDefault();
    closeModal();
  }
});
$('open-sidebar').onclick=()=>sidebar(true);$('close-sidebar').onclick=()=>sidebar(false);$('scrim').onclick=()=>sidebar(false);$('search').oninput=drawThreads;
$('new-chat').onclick=()=>newChat();$('welcome-new').onclick=()=>newChat();$('welcome-threads').onclick=()=>{if(innerWidth<=760)sidebar(true);else $('search').focus();};$('refresh-threads').onclick=()=>loadThreads();$('load-more').onclick=()=>loadThreads(true);
$('close-modal').onclick=closeModal;$('modal').onclick=event=>{if(event.target===$('modal'))closeModal();};$('open-settings').onclick=settings;$('activate-thread').onclick=activate;$('jump-latest').onclick=latest;
$('retry-sync').onclick=()=>{state.readFailures=0;state.view=null;scheduleRefresh(0);};
$('older-messages').onclick=()=>{
  if (state.historyError?.reset) {
    latest();state.historyCursor=null;state.view=null;scheduleRefresh(0);
  } else loadOlder(true);
};
watchHistory($('conversation'));$('composer').onsubmit=event=>{event.preventDefault();sendMessage();};
$('message').addEventListener('input',()=>{resizeMessage();saveDraft();if(typeof updateMention==='function')updateMention();});$('message').addEventListener('compositionstart',()=>{state.ime=true;state.imeGuard=true;});$('message').addEventListener('compositionend',()=>{state.ime=false;state.imeGuard=true;setTimeout(()=>{state.imeGuard=false;},250);});
$('message').addEventListener('keyup',event=>{if(event.key==='Enter'||event.key==='Escape')state.imeGuard=false;});$('message').addEventListener('keydown',event=>{if(typeof mentionKey==='function'&&mentionKey(event))return;if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing&&event.keyCode!==229&&event.which!==229&&!state.ime&&!state.imeGuard){event.preventDefault();sendMessage();}});
$('add-image').onclick=()=>$('image-input').click();
$('image-input').onchange=()=>uploadImages(Array.from($('image-input').files));
$('message').addEventListener('paste',event=>{const files=clipboardImageFiles(event.clipboardData);if(files.length){event.preventDefault();uploadImages(files);}});
if(typeof initializeWorkspace==='function')initializeWorkspace();
document.addEventListener('visibilitychange',()=>{
  saveDraft();
  if(document.hidden){state.eventSource?.close();cancelHistoryRead();pauseMessageReads();return;}
  if(state.workspaceHost)refreshHostWorkspace();
  if(state.session&&state.workspaceReady){connectEvents();refreshStatus();scheduleRefresh();loadThreads();queueMessageReads();}
});
window.addEventListener('pagehide',()=>{state.eventSource?.close();state.previewAbort?.abort();cancelHistoryRead();saveDraft();pauseMessageReads();});
window.addEventListener('resize',queueMessageReads);
(async()=>{
  try{
    if(typeof initializeHostWorkspace==='function')await initializeHostWorkspace();
    if(state.workspaceHost&&!state.workspaceReady){state.initializing=false;updateComposer();return;}
    state.session=await api('/api/session');
    const remote=state.session.host;
    state.host=state.workspaceHost?{...remote,id:'workspace/'+state.workspaceHost+'/'+remote.id,
      label:workspace.hosts.find(host=>host.id===state.workspaceHost)?.label||remote.label}:remote;
    $('host-name').textContent=state.host.label;
    if(typeof workspacePreferences==='function')workspacePreferences(true);
    if(typeof refreshUsage==='function')refreshUsage();
    restorePendingAction();
    await refreshStatus();loadThreads();connectEvents();
    if(typeof loadWorkspaceProjects==='function')loadWorkspaceProjects().catch(()=>{});
    if('codexPendingDrafts' in window){
      let restore=true;
      if(state.workspaceHost)try{restore=!sessionStorage.getItem('codex-workspace-imported');}catch(error){}
      if(restore&&window.codexImportDrafts(window.codexPendingDrafts)&&state.workspaceHost){
        try{sessionStorage.setItem('codex-workspace-imported','1');}catch(error){}
      }
      delete window.codexPendingDrafts;
    }
    state.nativeReady=state.nativeReady||!!window.codexNativeReady;
    restoreDraft();state.initializing=false;updateComposer();
    if(state.requestedThread)selectThread(state.requestedThread);
  }catch(error){
    notice(error.message||'连接已失效，请返回连接设置重连');
    if(!state.workspaceHost)$('thread-list').replaceChildren(node('div','list-empty','请重新连接电脑'));
  }
})();
