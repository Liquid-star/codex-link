/* Message-local TeX parsing. KaTeX and fonts are served by this gateway only. */
(function(scope){
  'use strict';
  const tick=String.fromCharCode(96),fenceStart=new RegExp('^[ \\t]*('+tick+'{3,}|~{3,})');
  const linkStart=/^!?\[[^\]\n]*\]\([^\)\n]+\)/;
  const maxFormulaChars=16384,maxFormulas=256;
  function endOfMath(text,start,right,singleDollar){
    let braces=0;
    for(let i=start;i<text.length&&i-start<=maxFormulaChars;i++){
      if(braces===0&&text.startsWith(right,i)){
        if(!singleDollar||(!/\s/.test(text[i-1]||' ')&&!/[\d$]/.test(text[i+1]||'')))return i;
      }
      if(text[i]==='\\')i++;
      else if(text[i]==='{')braces++;
      else if(text[i]==='}')braces=Math.max(0,braces-1);
    }
    return -1;
  }
  function prepare(source){
    const text=String(source||'');
    if(!/[\\$]/.test(text))return null;
    const nonce=Array.from(crypto.getRandomValues(new Uint32Array(4)),n=>n.toString(16)).join('-');
    const prefix='\uE000math-'+nonce+':',formulas=new Map(),parts=[];
    let literal=0,i=0;
    while(i<text.length&&formulas.size<maxFormulas){
      // Fenced and inline code retain literal delimiters, including an unfinished fence.
      if(i===0||text[i-1]==='\n'){
        const lineEnd=text.indexOf('\n',i),line=text.slice(i,lineEnd<0?text.length:lineEnd),fence=line.match(fenceStart);
        if(fence){
          const close=new RegExp('^[ \\t]*'+fence[1][0]+'{'+fence[1].length+',}[ \\t]*(?:\\n|$)','gm');
          close.lastIndex=lineEnd<0?text.length:lineEnd+1;
          const match=lineEnd<0?null:close.exec(text);i=match?close.lastIndex:text.length;continue;
        }
      }
      if(text[i]===tick){
        let count=1;while(text[i+count]===tick)count++;
        const delimiter=tick.repeat(count);let end=text.indexOf(delimiter,i+count);
        while(end>=0&&(text[end-1]===tick||text[end+count]===tick))end=text.indexOf(delimiter,end+count);
        i=end>=0?end+count:i+count;continue;
      }
      // Do not turn prices or TeX-looking URL/attachment labels into math.
      if(text[i]==='['||text[i]==='!'){
        const link=text.slice(i,i+8192).match(linkStart);if(link){i+=link[0].length;continue;}
      }
      let left=null,right=null,display=false;
      if(text[i]==='\\'){
        if(text[i+1]==='\\'||text[i+1]==='$'){i+=2;continue;}
        if(text[i+1]==='('){left='\\(';right='\\)';}
        else if(text[i+1]==='['){left='\\[';right='\\]';display=true;}
      }else if(text[i]==='$'){
        if(text[i+1]==='$'){left=right='$$';display=true;}
        else if(text[i+1]&&!/\s/.test(text[i+1]))left=right='$';
      }
      if(left){
        const end=endOfMath(text,i+left.length,right,left==='$');
        if(end>=0&&text.slice(i+left.length,end).trim()){
          const token=prefix+formulas.size+'\uE001',raw=text.slice(i,end+right.length);
          formulas.set(token,{tex:text.slice(i+left.length,end),raw,display});
          parts.push(text.slice(literal,i),display?'\n\n'+token+'\n\n':token);
          i=end+right.length;literal=i;continue;
        }
      }
      i++;
    }
    if(!formulas.size)return null;
    parts.push(text.slice(literal));
    return {text:parts.join(''),prefix,pattern:new RegExp(prefix+'\\d+\uE001','g'),formulas,macros:Object.create(null)};
  }
  function restore(text,context){return context?text.replace(context.pattern,token=>context.formulas.get(token)?.raw||token):text;}
  function create(formula,context){
    const element=document.createElement(formula.display?'div':'span');
    element.className=formula.display?'math-block':'math-inline';
    try{
      if(!scope.katex)throw Error('Math renderer unavailable');
      scope.katex.render(formula.tex,element,{displayMode:formula.display,output:'htmlAndMathml',
        trust:false,strict:'ignore',throwOnError:true,maxExpand:1000,maxSize:20,macros:context.macros});
    }catch(error){
      element.className+=' math-fallback';element.textContent=formula.raw;
      element.title='此公式暂时无法排版，已保留原文';
    }
    return element;
  }
  scope.CodexMath=Object.freeze({prepare,restore,create});
})(window);
