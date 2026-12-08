/* Actual Markdown lexer plus the vendored KaTeX parser, without network access. */
'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const katex=require('../web/vendor/katex-0.19.1/katex.min.js');
class Element{
  constructor(tag='div'){this.tagName=tag;this.childNodes=[];this.value='';this.style={};this.dataset={};this.isConnected=true;this.rect={top:0,bottom:20};this.classList={add(){},remove(){},contains(){return true},toggle(){}};}
  append(...items){this.childNodes.push(...items)} replaceChildren(...items){this.childNodes=items} addEventListener(){} setAttribute(){} querySelectorAll(){return []} focus(){} remove(){this.isConnected=false} getBoundingClientRect(){return this.rect}
}
const elements=new Map(),frames=[];
const document={hidden:false,getElementById(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id)},createElement:tag=>new Element(tag),createTextNode:text=>({textContent:text}),createDocumentFragment:()=>new Element(),addEventListener(){}};
const context=vm.createContext({document,console,URL,innerWidth:412,location:{origin:'http://127.0.0.1:1234'},navigator:{},window:{addEventListener(){}},crypto:require('node:crypto').webcrypto,TextEncoder,AbortController,Date,
  fetch:async()=>{throw Error('Network forbidden')},EventSource:class{close(){}},requestAnimationFrame:callback=>frames.push(callback),setTimeout(){},clearTimeout(){},localStorage:{getItem(){return null},setItem(){},removeItem(){}}});
context.window.katex={render(tex,element,options){element.mathOptions=options;element.mathHtml=katex.renderToString(tex,options);element.tex=tex;}};
vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/math.js'),'utf8'),context);
let source=fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8');source=source.slice(0,source.lastIndexOf('\n(async()=>'));vm.runInContext(source,context);
const run=code=>vm.runInContext(code,context,{timeout:2000});
const flat=e=>[e,...(e.childNodes||[]).flatMap(flat)],raw=e=>flat(e).map(n=>n.textContent||'').join('');
function render(input){context.input=input;return run('markdown(input)')}
const maths=e=>flat(e).filter(n=>n.mathHtml),fallbacks=e=>flat(e).filter(n=>n.className?.includes('math-fallback'));
let passed=0;function check(name,callback){callback();passed++;}
check('the reported calligraphic relation renders inline',()=>{const nodes=maths(render(String.raw`关系 \(\mathcal R(\cdot,\cdot)\)。`));assert.equal(nodes.length,1);assert.ok(nodes[0].mathHtml.includes('<math'));assert.ok(nodes[0].mathHtml.includes('mathvariant="script"'));assert.equal(nodes[0].mathOptions.displayMode,false);});
check('all four delimiters and multiline aligned equations',()=>{const result=render(String.raw`\(x_i\), $y^2$
\[
r=\mathcal R_\rho(P_c,P_p)
\]
$$\begin{aligned}a&=b+c\\d&=e\end{aligned}$$`);assert.equal(maths(result).length,4);assert.equal(maths(result).filter(n=>n.mathOptions.displayMode).length,2);});
check('code fences and inline code retain literal TeX',()=>{const ticks=String.fromCharCode(96),result=render(ticks+'\\(x\\)'+ticks+'\n\n'+ticks.repeat(3)+'tex\n\\[a\\]\n'+ticks.repeat(3)+'\n\n\\(y\\)');assert.equal(maths(result).length,1);assert.ok(flat(result).filter(n=>n.tagName==='code').every(n=>!n.mathHtml));assert.ok(raw(result).includes('\\[a\\]'));});
check('unfinished and longer code fences never expose math',()=>{for(const fence of ['```','````','~~~'])assert.equal(maths(render(fence+'tex\n\\(x\\)')).length,0);});
check('escaped delimiters and prices stay text',()=>{assert.equal(maths(render(String.raw`价格 $5 和 $10，转义 \$20，字面 \\(x\\)。`)).length,0);});
check('emphasis headings lists and table cells preserve math',()=>{const result=render(String.raw`### **关系 \(R\)**
- 代价 \(x*y\)

| 几何 | 距离 |
|---|---|
| \(P\) | $|x|$ |`);assert.equal(maths(result).length,4);assert.equal(flat(result).filter(n=>n.tagName==='td').length,2);assert.ok(flat(result).some(n=>n.tagName==='strong'));});
check('TeX-looking link labels and destinations stay unchanged',()=>{const result=render(String.raw`[\(source\)](https://example.com/$x$)`);assert.equal(maths(result).length,0);assert.equal(flat(result).find(n=>n.tagName==='a').href,'https://example.com/$x$');assert.ok(!raw(result).includes('\uE000'));});
check('unsupported formula safely falls back to full source',()=>{const input=String.raw`前 \(\notARealCommand{x}\) 后`,result=render(input);assert.equal(fallbacks(result).length,1);assert.ok(raw(result).includes(String.raw`\(\notARealCommand{x}\)`));});
check('untrusted TeX cannot load images links or HTML attributes',()=>{const result=render(String.raw`\(\includegraphics{https://evil.invalid/pixel}\) \(\href{javascript:alert(1)}{x}\) \(\htmlClass{evil}{x}\)`);for(const n of maths(result)){assert.equal(n.mathOptions.trust,false);assert.ok(!/<(?:img|a)\b|class="evil"|onerror\s*=/i.test(n.mathHtml));}assert.ok(!flat(result).some(n=>n.tagName==='img'||n.tagName==='a'));});
check('recursive macros terminate and raw HTML remains inert',()=>{assert.equal(fallbacks(render(String.raw`\(\def\a{\a}\a\)`)).length,1);assert.ok(!flat(render('<script>alert(1)</script>')).some(n=>n.tagName==='script'));});
check('macro definitions are scoped to a single message',()=>{const first=render(String.raw`\(\gdef\myrelation{R}\myrelation\) \(\myrelation\)`);assert.equal(maths(first).length,2);assert.equal(fallbacks(render(String.raw`\(\myrelation\)`)).length,1);});
check('user-specified dimensions have a finite cap',()=>{const result=maths(render(String.raw`\(\rule{100000em}{100000em}\)`))[0];assert.equal(result.mathOptions.maxSize,20);const sizes=[...result.mathHtml.matchAll(/(?:width|height):([\d.]+)em/g)].map(m=>Number(m[1]));assert.ok(sizes.length&&sizes.every(size=>size<=21));});
check('long-line fallback restores source without internal markers',()=>{const result=render('a'.repeat(9000)+String.raw`\(x\)`);assert.ok(!raw(result).includes('\uE000'));assert.ok(raw(result).includes(String.raw`\(x\)`));});
check('large formula counts remain bounded without hiding text',()=>{const result=render((String.raw`\(x\)`+' ').repeat(260));assert.equal(maths(result).length,256);assert.ok(raw(result).includes(String.raw`\(x\)`));assert.ok(!raw(result).includes('\uE000'));});
(async()=>{
  run('state.threadId="thread";state.session={instance:"instance"};state.view={epoch:"epoch"}');context.prefix=String.raw`结果 \(\mathcal R(`;
  const element=run('renderItem({type:"agentMessage",text:prefix,body:{version:"v",offset:prefix.length,next:"cursor"}})');assert.equal(maths(element).length,0);
  context.testApi=async()=>({text:String.raw`\cdot,\cdot)\)。`,offset:40,version:'v',next:null});run('api=testApi');await run('loadMessageRead([...state.messageReads.values()][0])');assert.equal(maths(element).length,1);assert.ok(!raw(element).includes('\uE000'));passed++;
  console.log(JSON.stringify({passed,scope:'four TeX delimiters, multiline math, Markdown/code/currency isolation, live continuation, local KaTeX safety and bounded work'}));
})().catch(error=>{console.error(error);process.exitCode=1});
