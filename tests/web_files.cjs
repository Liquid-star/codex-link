/* File cards are inert until clicked and keep authenticated downloads on /api/media. */
'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
class Element{
  constructor(tag='div'){this.tagName=tag;this.childNodes=[];this.events={};this.style={};this.value='';this.dataset={};this.classList={toggle(){},add(){},remove(){},contains(){return true}};this.scrollHeight=0;this.clientHeight=100;}
  append(...v){this.childNodes.push(...v)} replaceChildren(...v){this.childNodes=v} addEventListener(n,f){this.events[n]=f} setAttribute(n,v){this[n]=v} querySelectorAll(){return []} focus(){}
}
const elements=new Map();const document={getElementById(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id)},createElement:tag=>new Element(tag),createTextNode:text=>({textContent:text}),createDocumentFragment:()=>new Element(),addEventListener(){}};
let fetches=0;
const context=vm.createContext({document,console,URL,innerWidth:412,location:{origin:'http://127.0.0.1:1234'},window:{addEventListener(){}},navigator:{},crypto:require('node:crypto').webcrypto,TextEncoder,TextDecoder,AbortController,fetch:async()=>{fetches++;throw Error('not expected')},setTimeout(){},clearTimeout(){},requestAnimationFrame(){},EventSource:class{close(){}},localStorage:{getItem(){return null},setItem(){},removeItem(){}}});
let source=fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8');source=source.slice(0,source.lastIndexOf('\n(async()=>'));vm.runInContext(source,context);const run=code=>vm.runInContext(code,context);
const flatten=element=>[element,...(element.childNodes||[]).flatMap(flatten)];run('state.threadId="test-thread"');let passed=0;
let card=flatten(run('fileCard({path:"/tmp/中文 PDF.pdf",name:"中文版.pdf",kind:"pdf"})'));
assert.ok(card.some(item=>item.tagName==='button'&&item.textContent==='查看 PDF'));passed++;
const download=card.find(item=>item.tagName==='a');assert.ok(download.href.startsWith('/api/media?thread=test-thread&path='));assert.equal(download.download,'中文版.pdf');assert.equal(new URL(download.href,context.location.origin).searchParams.get('download'),'1');assert.ok(decodeURIComponent(download.href).includes('/tmp/中文 PDF.pdf'));passed++;
assert.equal(fetches,0);passed++;
card=flatten(run('fileCard({path:"javascript:alert(1)",name:"bad.pdf",kind:"pdf"})'));assert.ok(!card.some(item=>item.tagName==='a'||item.tagName==='button'));passed++;
card=flatten(run('fileCard({path:"/tmp/plain.pdf",name:"<img src=x onerror=alert(1)>",kind:"pdf"})'));assert.ok(!card.some(item=>item.tagName==='img'));assert.ok(card.some(item=>item.textContent?.includes('<img')));passed++;
run('openPdf=(url,name,onBack,page)=>{window.preview={url,name,page}}');
let links=flatten(run('markdown("[read](/tmp/a.pdf)")')).filter(item=>item.tagName==='a');assert.equal(typeof links[0].onclick,'function');let prevented=false;links[0].onclick({preventDefault(){prevented=true}});assert.equal(prevented,true);assert.ok(context.window.preview.url.includes('/api/media'));passed++;
for (const destination of ['</tmp/论文 (7).pdf#page=9>', '/tmp/论文%20%287%29.pdf#page=9', '/tmp/论文(7).pdf#page=9']) {
  const pageLink=flatten(run('markdown('+JSON.stringify('[第九页]('+destination+')')+')')).find(item=>item.tagName==='a');
  pageLink.onclick({preventDefault(){}});
  assert.equal(context.window.preview.page,9);
  const query=new URL(context.window.preview.url,context.location.origin).searchParams;
  assert.equal(query.get('path'),destination.includes('论文(7)')?'/tmp/论文(7).pdf':'/tmp/论文 (7).pdf');
  assert.equal(query.get('thread'),'test-thread');passed++;
}
links=flatten(run('markdown("[external](https://example.com/a.pdf)")')).filter(item=>item.tagName==='a');assert.equal(links[0].onclick,undefined);assert.equal(links[0].href,'https://example.com/a.pdf');passed++;
run('state.workspaceHost="computer";openImage=(url,name)=>{window.imagePreview={url,name}}');
const imageLink=flatten(run('markdown("[查看 computer 截图](</tmp/computer 截图.PNG>)")')).find(item=>item.tagName==='a');
const imageTarget=new URL(imageLink.href,context.location.origin);
assert.equal(imageTarget.searchParams.get('path'),'/tmp/computer 截图.PNG');
assert.equal(imageTarget.searchParams.get('linkHost'),'computer');
assert.equal(imageLink['aria-haspopup'],'dialog');
prevented=false;imageLink.onclick({preventDefault(){prevented=true}});
assert.equal(prevented,true);
assert.equal(context.window.imagePreview.url,imageLink.href);
assert.equal(context.window.imagePreview.name,'查看 computer 截图');
assert.equal(fetches,0);passed++;
const thumbnail=run('image("/tmp/image.gif","动图")');
assert.ok(thumbnail.src.endsWith('&preview=1'));
thumbnail.onclick();
assert.ok(!context.window.imagePreview.url.includes('preview=1'));
assert.equal(context.window.imagePreview.name,'动图');passed++;
for(const destination of ['https://example.com/a.png','/tmp/archive.zip','http://127.0.0.1:1234/api/media?thread=test-thread&path=example.png&download=1']){
  links=flatten(run('markdown('+JSON.stringify('[文件]('+destination+')')+')')).filter(item=>item.tagName==='a');
  assert.equal(links[0].onclick,undefined,destination);passed++;
}
run('state.workspaceHost="windows"');
for (const value of [String.raw`C:\Users\owner\work\中文截图.png`,'file:///C:/Users/owner/work/image.png']) {
  const media=new URL(run('mediaUrl('+JSON.stringify(value)+')'),context.location.origin);
  assert.equal(media.searchParams.get('path'),value.startsWith('file:')?'C:/Users/owner/work/image.png':value.replaceAll('\\','/'));
  assert.equal(media.searchParams.get('linkHost'),'windows');
  passed++;
}
const installer = String.raw`[安装](<D:\Projects\测试 版 (2)\setup.apk>)`;
const installerLink=flatten(run('markdown('+JSON.stringify(installer)+')')).find(item=>item.tagName==='a');
const installerTarget=new URL(installerLink.href,context.location.origin);
assert.equal(installerTarget.searchParams.get('path'),'D:/Projects/测试 版 (2)/setup.apk');
assert.equal(installerTarget.searchParams.get('linkHost'),'windows');
passed++;
assert.equal(run('mediaUrl("file://remote/share/image.png")'),null);passed++;
run('openFileText=(url,name,line)=>{window.textPreview={url,name,line}}');
for(const [reference, expectedPath, expectedLine] of [
  ['AGENTS.md:3','AGENTS.md',3],
  ['</home/owner/项目 文档/AGENTS.md:3>','/home/owner/项目 文档/AGENTS.md',3],
  [String.raw`<D:\Projects\我的项目\AGENTS.md:14:2>`,'D:/Projects/我的项目/AGENTS.md',14],
  ['file:///D:/Projects/My%20Docs/AGENTS.md#L27','D:/Projects/My Docs/AGENTS.md',27],
  ['http://127.0.0.1:1234/api/media?thread=test-thread&path=%2Ftmp%2FAGENTS.md%3A9','/tmp/AGENTS.md',9],
]){
  const link=flatten(run('markdown('+JSON.stringify('[文件]('+reference+')')+')')).find(item=>item.tagName==='a');
  const url=new URL(link.href,context.location.origin);
  assert.equal(url.searchParams.get('thread'),'test-thread');
  assert.equal(url.searchParams.get('path'),expectedPath);
  assert.equal(url.searchParams.get('linkHost'),'windows');
  assert.equal(link['aria-haspopup'],'dialog');
  prevented=false;link.onclick({preventDefault(){prevented=true}});
  assert.equal(prevented,true);
  assert.equal(context.window.textPreview.name,'AGENTS.md');
  assert.equal(context.window.textPreview.line,expectedLine);
  passed++;
}
run('state.workspaceHost=null');
run('navigator.userAgent="CodexLinkNative/0.2.0"');card=flatten(run('fileCard({path:"/tmp/a.pdf",name:"a.pdf",kind:"pdf"})'));assert.equal(card.find(item=>item.tagName==='a').textContent,'下载需升级客户端');passed++;
card=flatten(run('fileCard({path:"/tmp/Codex-Link-0.2.1.apk",name:"Codex-Link-0.2.1.apk",kind:"file"})'));assert.equal(card.find(item=>item.tagName==='a').onclick,undefined);passed++;
run('navigator.userAgent="CodexLinkNative/0.2.1"');card=flatten(run('fileCard({path:"/tmp/a.pdf",name:"a.pdf",kind:"pdf"})'));assert.equal(card.find(item=>item.tagName==='a').onclick,undefined);passed++;
assert.equal(run('htmlFrameSupported()'),false);
run('navigator.userAgent="CodexLinkNative/0.2.18"');
assert.equal(run('htmlFrameSupported()'),true);
run('openHtml=(url,name)=>{window.htmlPreview={url,name}}');
const report=flatten(run('markdown("[报告](/tmp/report%20%282%29.html)")')).find(item=>item.tagName==='a');
report.onclick({preventDefault(){}});
assert.equal(new URL(context.window.htmlPreview.url,context.location.origin).searchParams.get('path'),'/tmp/report (2).html');
passed++;
run('state.workspaceHost="computer"');
const otherDashboard=flatten(run('markdown("[其他](http://127.0.0.1:5174/dashboard/)")')).find(item=>item.tagName==='a');
assert.equal(otherDashboard.href,'#');passed++;
run('navigator.userAgent="CodexLinkNative/0.2.19 CodexLinkSites/1"');
for(const url of ['http://localhost:3000/dash?x=1','http://127.0.0.1:4000/garden/',
                  'http://127.0.0.1:5174/report/','http://[::1]:5173/app']) {
  const item=flatten(run('markdown('+JSON.stringify('[站点]('+url+')')+')')).find(link=>link.tagName==='a');
  const target=new URL(item.href,context.location.origin);
  assert.equal(target.pathname,'/api/site-preview/start');
  assert.equal(target.searchParams.get('url'),url);
  assert.equal(target.searchParams.get('linkHost'),'computer');
  assert.equal(item.onclick,undefined);passed++;
}

async function assertTextRange(){
  const file=Buffer.from('# 中文\n第三行');
  context.fetch=async(url,options)=>{
    assert.equal(url,'/api/media?thread=test-thread&path=AGENTS.md');
    assert.equal(options.credentials,'same-origin');
    assert.equal(options.redirect,'error');
    assert.equal(options.headers.Range,'bytes=0-32767');
    return new Response(file,{status:206,headers:{'Content-Length':String(file.length),'Content-Range':'bytes 0-'+(file.length-1)+'/'+file.length}});
  };
  const load=()=>run('readFileText("/api/media?thread=test-thread&path=AGENTS.md",new AbortController().signal)');
  const complete=await load();
  assert.equal(complete.text,file.toString('utf8'));
  assert.equal(complete.truncated,false);passed++;
  context.fetch=async()=>new Response(Buffer.from([0x61,0xe4]),{status:206,headers:{'Content-Length':'2','Content-Range':'bytes 0-1/20'}});
  const partial=await load();
  assert.equal(partial.text,'a');
  assert.equal(partial.truncated,true);passed++;
  for(const [status,headers,message] of [
    [206,{'Content-Length':'2','Content-Range':'bytes 3-4/20'},/范围无效/],
    [200,{'Content-Length':'32769'},/无法分段预览/],
    [404,{},/文件不存在/],
  ]){
    context.fetch=async()=>new Response('ab',{status,headers});
    await assert.rejects(load(),message);passed++;
  }
  context.fetch=async()=>new Response(null,{status:416,headers:{'Content-Range':'bytes */0'}});
  assert.equal((await load()).text,'');passed++;
}
assertTextRange().then(()=>{
  console.log(JSON.stringify({passed,scope:'bounded linked text, Codex line references, image and PDF previews, authenticated download route and external links'}));
}).catch(error=>{console.error(error);process.exitCode=1;});
