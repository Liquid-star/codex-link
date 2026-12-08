'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { performance } = require('node:perf_hooks');

const web = path.join(__dirname, '..', 'web');
const output = [];
const context = vm.createContext({ console, performance, TextEncoder, setTimeout, clearTimeout,
  onmessage: null, postMessage(message) { output.push(message); } });
context.self = context;
context.importScripts = file => {
  assert.equal(file, '/vendor/mermaid-flow-1.1.3/flowchart.min.js');
  vm.runInContext(fs.readFileSync(path.join(web, file), 'utf8'), context);
};
vm.runInContext(fs.readFileSync(path.join(web, 'flowchart-worker.js'), 'utf8'), context);
assert.equal(output.pop().ready, true);

const request = source => {
  context.onmessage({ data: source });
  return output.pop().result;
};
const flow = request('flowchart TD\nA[开始] --> B{是否就绪？}\nB -->|是| C([完成])\nB -->|否| A');
assert.ok(flow.height > flow.width && flow.svg.includes('是否就绪？'));
assert.equal((flow.svg.match(/<polyline\b/g) || []).length, 3);
assert.ok(flow.svg.includes('data-label="是"') && flow.svg.includes('data-label="否"'));

const compact = request('graph LR;A-->B;B["结果;完成"]');
assert.ok(compact.width > compact.height && compact.svg.includes('data-label="结果;完成"'));
assert.match(compact.svg, /<polyline [^>]+data-from="A"[^>]+data-to="B"/);

const compound = request('flowchart LR\n%% preparation\nsubgraph stage [准备阶段]\nA["部署<br/>检查"] --> B\nend\nB -.-> C((完成))');
assert.ok(compound.svg.includes('class="subgraph"') && compound.svg.includes('准备阶段'));
assert.ok(compound.svg.includes('stroke-dasharray'));

const safe = request('graph TD\nA["<b>就绪</b> <img src=external>"] --> B\nstyle A fill:#e0f0e3,stroke:url(https://invalid.example)');
assert.ok(safe.svg.includes('&lt;img') && safe.svg.includes('fill="#e0f0e3"'));
assert.doesNotMatch(safe.svg, /<img|<style|<script|<foreignObject|@import|invalid\.example/i);

for (const source of [
  'flowchart TD\nclick A "https://invalid.example"\nA --> B',
  '%%{init: {}}%%\nflowchart TD\nA --> B',
  'flowchart TD\nA -->',
  'flowchart TD\nsubgraph unfinished\nA --> B',
  'flowchart TD\n' + '甲'.repeat(9000),
  'flowchart TD\n' + Array.from({ length: 21 }, (_, index) => 'a' + index).join(' & ') +
    ' --> ' + Array.from({ length: 21 }, (_, index) => 'b' + index).join(' & '),
  'sequenceDiagram\nA->>B: hello',
]) assert.equal(request(source), null);

console.log(JSON.stringify({ passed: 11, scope: 'flowchart worker, labels, compact syntax, subgraphs, SVG isolation, fallback and resource limits' }));
