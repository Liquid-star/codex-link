/* Exercise workspace gestures, project routing, composer and foreground quota scheduling. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const elements = new Map();
const events = new Map();
const stored = new Map();
const pageEvents = new Map(), timers = new Map();
let now = 1700000000000, nextTimer = 0;
class Element {
  constructor() {
    this.handlers = new Map();
    this.childNodes = [];
    this.value = '';
    this.style = {};
    this.dataset = {};
    this.isConnected = true;
    this.classList = {add(){}, remove(){}, toggle(){}};
  }
  addEventListener(name, handler) { this.handlers.set(name, handler); }
  closest() { return element('main'); }
  contains(target) { return target === element('message'); }
  focus() {}
  select() {}
  append(...items) { this.childNodes.push(...items); }
  replaceChildren(...items) { this.childNodes = items; }
  setAttribute() {}
}
function element(id) {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
}
const window = {addEventListener(name, handler) { events.set(name, handler); }};
const document = {getElementById: element, hidden: false, addEventListener(name, handler) {
  pageEvents.set(name, [...(pageEvents.get(name) || []), handler]);
}, createElement: () => new Element(), createDocumentFragment: () => new Element(),
  createTextNode: text => ({textContent: text})};
const context = vm.createContext({window, document, URL, URLSearchParams, navigator: {}, console,
  Date: class extends Date { static now() { return now; } }, TextEncoder, AbortController, EventSource: class {},
  setTimeout(callback, delay){const id = ++nextTimer; timers.set(id, {callback, delay}); return id;},
  clearTimeout(id){timers.delete(id);},
  requestAnimationFrame(){}, crypto: require('node:crypto').webcrypto,
  localStorage: {getItem(key){return stored.get(key)??null;}, setItem(key,value){stored.set(key,value);}}
});
for (const name of ['workspace.js', 'app.js']) {
  let code = fs.readFileSync(path.join(__dirname, '..', 'web', name), 'utf8');
  if (name === 'app.js') code = code.slice(0, code.lastIndexOf('\n(async()=>'));
  vm.runInContext(code, context);
}
const run = code => vm.runInContext(code, context);
const image = {name: 'test.png', type: 'image/png', size: 20};
const pdf = {name: '结果.pdf', type: 'application/pdf', size: 100};
run('state.snapshot={live:true}; state.threadId="one"');
context.originalUpload = run('uploadAttachments');
const seen = [];
context.captureUpload = (files, imagesOnly) => seen.push({files, imagesOnly});
run('uploadAttachments=captureUpload');

let handled = false;
const transfer = {types: ['Files'], files: [image, pdf]};
events.get('dragover')({dataTransfer: transfer, target: element('message'), preventDefault(){ handled = true; }});
assert.equal(handled, true);
assert.equal(transfer.dropEffect, 'copy');
events.get('drop')({dataTransfer: transfer, target: element('message'), preventDefault(){}});
assert.equal(seen[0].files[0], image);
assert.equal(seen[0].files[1], pdf);
assert.equal(seen[0].imagesOnly, undefined);
events.get('drop')({dataTransfer: transfer, target: element('sidebar'), preventDefault(){}});
assert.equal(seen.length, 1);

const paste = element('message').handlers.get('paste');
const clipboardData = {files: [], items: [{kind: 'file', type: 'image/png', getAsFile: () => image}]};
paste({clipboardData, preventDefault(){}});
assert.equal(seen[1].files[0], image);
assert.equal(seen[1].imagesOnly, true);
paste({clipboardData: {files: [], items: [{kind: 'string', type: 'text/plain'}]},
  preventDefault(){ throw Error('Ordinary paste must remain a text input'); }});

run('state.projects=[{projectId:"parent",path:"/projects/p",label:"Parent"},{projectId:"nested",path:"/projects/p/nested",label:"Nested"}]');
assert.equal(run('projectForThread({cwd:"/projects/p/nested/sub"})?.projectId'), 'nested');
assert.equal(run('projectForThread({cwd:"/projects/p-other"})?.projectId'), undefined);
context.passiveProjects = [
  {projectId: 'parent', path: 'C:\\Jobs\\Report', label: 'Windows 报告'},
  {projectId: 'nested', path: 'C:\\Jobs\\Report\\Draft', label: 'Windows 草稿'}
];
assert.equal(run('projectForThread({cwd:"c:/JOBS/REPORT/Draft/sub"}, passiveProjects)?.projectId'), 'nested');
assert.equal(run('projectForThread({cwd:"C:/Jobs/Report-Archive"}, passiveProjects)?.projectId'), undefined);

(async () => {
  context.droppedPdf = pdf;
  const identity = 'a'.repeat(32);
  context.fileApi = async (url, request) => {
    assert.equal(url, '/api/upload-file');
    assert.equal(request.body, pdf);
    assert.equal(request.headers['Content-Type'], 'application/octet-stream');
    assert.equal(decodeURIComponent(request.headers['X-File-Name']), pdf.name);
    return {id: identity, name: pdf.name};
  };
  run('api=fileApi;uploadAttachments=originalUpload;state.initializing=false');
  await run('uploadAttachments([droppedPdf])');
  assert.equal(run('state.uploadedFiles[0]?.id'), identity);
  assert.equal(element('send').disabled, false);
  let sent;
  context.send = (value, acknowledge) => { sent = value; acknowledge(); };
  await run('mutate=send;sendMessage()');
  assert.equal(sent.uploadedFiles[0]?.id, identity);
  assert.equal(sent.uploadedFiles[0]?.name, pdf.name);
  assert.equal(run('state.uploadedFiles.length'), 0);

  let finishUpload;
  context.slowUpload = () => new Promise(resolve => { finishUpload = resolve; });
  run('api=slowUpload;state.host={id:"fixture"}');
  const delayed = run('uploadAttachments([droppedPdf])');
  run('state.threadId="two";restoreDraft()');
  finishUpload({id: identity, name: pdf.name});
  await delayed;
  assert.equal(run('state.uploadedFiles.length'), 0);
  assert.equal(JSON.parse(stored.get('codex-link:fixture:one')).uploadedFiles[0].name, pdf.name);
  assert.equal(stored.has('codex-link:fixture:two'), false);

  let reads = 0;
  context.usageApi = async url => {
    assert.equal(url, '/api/usage');
    reads++;
    if (reads === 3) throw Error('offline');
    return {asOf: now / 1000, windows: [{name: 'Codex', windowMinutes: 10080, remainingPercent: 74 - reads}]};
  };
  run('state.session={instance:"fixture"};api=usageApi');
  const first = run('refreshUsage()');
  assert.equal(first, run('refreshUsage()'));
  await first;
  assert.equal(reads, 1);
  assert.equal(element('quota-summary').textContent, '每周 73%');
  const timer = timers.get(run('workspace.usage.timer'));
  assert.equal(timer.delay, 60000);
  now += timer.delay;
  await timer.callback();
  assert.equal(element('quota-summary').textContent, '每周 72%');
  document.hidden = true;
  pageEvents.get('visibilitychange')[0]();
  assert.equal(run('workspace.usage.timer'), null);
  now += 60000;
  document.hidden = false;
  await pageEvents.get('visibilitychange')[0]();
  assert.equal(reads, 3);
  assert.equal(element('quota-summary').textContent, '每周 72%');
  assert.equal(element('quota-stale').hidden, false);
  context.legacyDrafts = {hostId: 'registered-office', drafts: {
    'codex-link:registered-office:two': JSON.stringify({text: '旧版草稿'})
  }};
  run('state.session.host={id:"registered-office"};workspace.primary="computer";state.workspaceHost="win";state.host={id:"workspace/win/registered-office"}');
  assert.equal(run('window.codexImportDrafts(legacyDrafts)'), false);
  assert.equal(stored.has('codex-link:workspace/win/registered-office:two'), false);
  run('state.workspaceHost="computer";state.host={id:"workspace/computer/registered-office"}');
  assert.equal(run('window.codexImportDrafts(legacyDrafts)'), true);
  assert.equal(element('message').value, '旧版草稿');

  const thread = {id: '11111111-1111-4111-8111-111111111111', title: '一份完整的会话名称',
    cwd: 'c:/Jobs/Report/Draft/sub'};
  let releaseProjects;
  context.projectApi = (url, request) => {
    assert.equal(url, '/api/projects');
    assert.equal(request.host, 'win');
    return new Promise(resolve => { releaseProjects = resolve; });
  };
  context.passiveThread = thread;
  run('workspace.hosts=[{id:"computer",status:"online"},{id:"win",status:"online",generation:"active"}];' +
    'workspace.mode="project";catalogForHost("win").threads=[passiveThread];api=projectApi');
  const load = run('loadHostProjects(workspace.hosts[1])');
  await run('loadHostProjects(workspace.hosts[1])');
  releaseProjects({projects: context.passiveProjects});
  await load;
  const groups = element('thread-list').childNodes[0].childNodes[1].childNodes[1].childNodes;
  const heading = groups[0].childNodes[0].childNodes[0];
  assert.equal(heading.childNodes[0].textContent, 'Windows 草稿');
  assert.equal(groups[0].childNodes[0].childNodes.length, 1, 'Passive projects cannot create on the current host');
  assert.equal(run('state.projects[1].label'), 'Nested');
  run('workspace.collapsed.add("computer/nested");drawThreads()');
  assert.equal(element('thread-list').childNodes[0].childNodes[1].childNodes[1].childNodes[0].childNodes.length, 2);

  const stale = run('loadHostProjects(workspace.hosts[1])');
  run('workspace.hosts[1]={id:"win",status:"online",generation:"next"}');
  releaseProjects({projects: []});
  await stale;
  assert.equal(run('catalogForHost("win").projects.length'), 2);

  let opened;
  context.captureOpen = (host, id) => { opened = {host, id}; };
  run('openHostThread=captureOpen');
  const [button, more] = run('threadRow(passiveThread, "win")').childNodes;
  const press = {pointerId: 1, button: 0, clientX: 20, clientY: 45};
  const holdTimer = () => Array.from(timers.values()).find(timer => timer.delay === 500);
  button.onpointerdown(press);
  button.onpointermove({...press, clientY: 85});
  assert.equal(holdTimer(), undefined, 'Scrolling cancels the pending hold');
  button.onpointerdown(press);
  button.onpointerup(press);
  button.onclick({detail: 1});
  assert.deepEqual(opened, {host: 'win', id: thread.id});
  opened = null;
  button.onpointerdown(press);
  run('drawThreads()');
  assert.ok(run('workspace.redrawAfterPress'));
  holdTimer().callback();
  button.onpointerup(press);
  let releaseConsumed = false;
  events.get('click')({detail: 1, preventDefault(){}, stopImmediatePropagation(){ releaseConsumed = true; }});
  assert.equal(releaseConsumed, true, 'The hold release cannot hit the new dialog backdrop');
  button.onclick({detail: 1});
  assert.equal(opened, null);
  const actions = element('modal-body').childNodes[1].childNodes;
  assert.deepEqual(actions.map(action => action.textContent), ['复制名称和会话 ID']);
  let copied;
  context.navigator.clipboard = {writeText: async value => { copied = value; }};
  await actions[0].onclick();
  assert.equal(copied, thread.title + '\nCodex 会话 ID：' + thread.id);
  more.onclick();
  context.navigator.clipboard = {writeText: async () => { throw Error('unavailable'); }};
  await element('modal-body').childNodes[1].childNodes[0].onclick();
  const fallback = element('modal-body').childNodes[0].childNodes.find(item => item.value === copied);
  assert.equal(fallback?.readOnly, true);
  assert.equal(opened, null);

  const remoteHost = 'native:ssh-wing';
  const remote = {...thread, hostId: remoteHost, hostLabel: '对面的 Windows'};
  const requested = [];
  context.mentionApi = async (url, request) => {
    assert.equal(request.host, 'computer');
    const params = new URL(url, 'http://127.0.0.1').searchParams;
    requested.push(Object.fromEntries(params));
    if (!params.get('q')) return {hosts: [{id: remoteHost, label: remote.hostLabel}], threads: [remote]};
    return params.get('hostId') ? {threads: [remote], nextCursor: 'native-next'} : {threads: [thread]};
  };
  const input = element('message');
  input.value = '@完整';
  input.selectionStart = input.selectionEnd = input.value.length;
  input.setRangeText = (text, start, end) => { input.value = input.value.slice(0, start) + text + input.value.slice(end); };
  context.remoteThread = remote;
  run('state.snapshot={live:true};state.threadId="two";state.workspaceReady=true;state.workspaceReadOnly=false;' +
      'state.references=[];state.ime=false;state.imeGuard=false;state.nativeReady=true;state.uncertain=null;api=mentionApi');
  run('updateMention()');
  await run('searchMentions(workspace.mention)');
  assert.equal(run('workspace.mention.items.length'), 2);
  assert.ok(requested.some(params => params.hostId === remoteHost && params.scope === 'mentions'));
  assert.equal(element('mention-popup').childNodes[2].childNodes[0].textContent, remote.hostLabel);
  run('pickMention(workspace.mention, remoteThread)');
  assert.equal(run('state.references[0].hostId'), remoteHost);
  run('restoreDraft()');
  assert.equal(run('state.references[0].hostLabel'), remote.hostLabel);
  context.localThread = thread;
  run('addReference(localThread)');
  input.value = '汇总两个会话';
  let mentionSent;
  context.captureSend = async (payload, done) => { mentionSent = payload; done(); };
  run('mutate=captureSend;resizeMessage()');
  await run('sendMessage()');
  assert.deepEqual(JSON.parse(JSON.stringify(mentionSent.references)), [{hostId: remoteHost, threadId: thread.id}, thread.id]);
  assert.equal(run('state.references.length'), 0);

  let answerSent;
  context.captureAnswer = async payload => { answerSent = payload; return {ok: true}; };
  context.question = {token: 'question-token', type: 'question', method: 'codex/asyncQuestion',
    questionForm: {canAnswer: true, canSkip: true, questions: [{id: 'example', question: '是否继续？', options: []}]}};
  run('state.snapshot={live:true,activeTurnId:"running",requests:[question]};' +
    'state.threadId="two";mutate=captureAnswer;updateComposer()');
  assert.equal(element('send').disabled, false);
  assert.equal(element('pending-requests').textContent, 'Codex 有个问题 · 查看');
  const questionCard = run('renderRequestCard(question,"two")');
  const buttons = questionCard.childNodes[2].childNodes.at(-1).childNodes;
  assert.deepEqual(buttons.map(button => button.textContent), ['提交回答', '跳过']);
  await buttons[1].onclick();
  assert.deepEqual(JSON.parse(JSON.stringify(answerSent)),
    {kind: 'answer', threadId: 'two', requestToken: 'question-token', decision: 'skip'});
  run('state.snapshot.requests=[{...question,method:"item/tool/requestUserInput"}];updateComposer()');
  assert.equal(element('send').disabled, true, 'A blocking native question still gates the main composer');

  const zyProject = {projectId: 'board', label: '主页项目', path: '/projects/viewer'};
  const winProject = {projectId: 'board', label: 'Windows 项目', path: 'G:\\Jobs\\Viewer'};
  const zyOlder = {id: '33333333-3333-4333-8333-333333333333', title: '主页旧会话', cwd: '/projects/viewer/notes'};
  const winRecent = {id: zyOlder.id, title: 'Windows 常用会话', cwd: 'G:\\Jobs\\Viewer'};
  const winOlder = {id: '44444444-4444-4444-8444-444444444444', title: 'Windows 旧会话', cwd: 'g:/jobs/VIEWER/notes'};
  const unrelated = {id: '55555555-5555-4555-8555-555555555555', title: '无关会话', cwd: '/projects/viewer-sibling'};
  const scans = [];
  Object.assign(context, {zyProject, winProject, winRecent});
  context.readProjectCatalog = async (url, {host}) => {
    const parsed = new URL(url, 'http://127.0.0.1');
    assert.equal(parsed.pathname, '/api/threads');
    const cursor = parsed.searchParams.get('cursor');
    scans.push([host, cursor]);
    if (host === 'computer') {
      if (cursor === 'zy-2') return {threads: [unrelated], nextCursor: 'zy-3'};
      assert.equal(cursor, 'zy-3');
      return {threads: [zyOlder, unrelated], nextCursor: null};
    }
    assert.equal(host, 'win');
    assert.equal(cursor, 'win-2');
    return {threads: [winRecent, winOlder], nextCursor: null};
  };
  run('state.workspaceHost="computer";state.session={instance:"test"};state.workspaceReady=true;' +
      'workspace.mode="project";workspace.collapsed.clear();workspace.hostClosed.clear();' +
      'workspace.hosts=[{id:"computer",status:"online",generation:"z"}, {id:"win",status:"online",generation:"w"}];' +
      'state.projects=[zyProject];state.threads=[];state.cursor="zy-2";' +
      'Object.assign(catalogForHost("win"),{projects:[winProject],threads:[winRecent],cursor:"win-2",generation:"w"});' +
      'api=readProjectCatalog;drawThreads()');
  const groupFor = host => element('thread-list').childNodes[0].childNodes
    .find(folder => folder.dataset.host === host).childNodes[1].childNodes[0];
  const shownThreads = host => groupFor(host).childNodes.map(row => row.childNodes[0]?.dataset?.threadId).filter(Boolean);
  assert.equal(groupFor('computer').childNodes.length, 1);
  assert.equal(scans.length, 0, 'Project history waits for the user to open the folder');
  await groupFor('computer').childNodes[0].childNodes[0].onclick();
  assert.deepEqual(scans, [['computer', 'zy-2'], ['computer', 'zy-3']]);
  assert.deepEqual(shownThreads('computer'), [zyOlder.id]);
  assert.equal(run('state.threads.length'), 0, 'Looking inside one project does not page the recent list');
  await groupFor('win').childNodes.find(button => button.textContent === '加载本项目更早会话').onclick();
  assert.deepEqual(scans.at(-1), ['win', 'win-2']);
  assert.deepEqual(shownThreads('win'), [winRecent.id, winOlder.id]);
  assert.deepEqual(shownThreads('computer'), [zyOlder.id], 'The same project ID can exist on both hosts');
  const olderRow = groupFor('win').childNodes[2].childNodes[0];
  olderRow.onclick({detail: 1});
  assert.deepEqual(opened, {host: 'win', id: winOlder.id});

  let emptyReads = 0;
  context.emptyCatalog = async () => ({threads: [unrelated], nextCursor: ++emptyReads === 5 ? null : 'older-' + emptyReads});
  run('workspace.projectHistory.clear();state.cursor=null;api=emptyCatalog;drawThreads()');
  await groupFor('computer').childNodes[0].childNodes[0].onclick();
  assert.equal(emptyReads, 4, 'A tap scans at most four metadata pages');
  await groupFor('computer').childNodes.find(button => button.textContent === '继续查找项目会话').onclick();
  assert.equal(emptyReads, 5);
  assert.equal(groupFor('computer').childNodes[1].textContent, '此项目暂无会话');
  console.log(JSON.stringify({passed: 21, scope: 'workspace interactions, question skip and bounded per-host project history'}));
})().catch(error => { console.error(error); process.exitCode = 1; });
