'use strict';

importScripts('/vendor/mermaid-flow-1.1.3/flowchart.min.js');

const colors = {
  '--bg': '#fcfdfa', '--_text': '#243b2d', '--_text-sec': '#3f5c4b',
  '--_node-fill': '#ecf4ec', '--_node-stroke': '#8ba897',
  '--_line': '#648575', '--_arrow': '#357052', '--_group-fill': '#fcfdfa',
  '--_group-hdr': '#eef4ef', '--_inner-stroke': '#cbdacb'
};

function statements(source) {
  if (typeof source !== 'string' || source.length > 24000 ||
      new TextEncoder().encode(source).length > 24000) {
    throw new Error('Flowchart is too long');
  }
  const result = [];
  for (const line of source.split(/\r?\n/)) {
    const brackets = [];
    let quote = false;
    let edgeLabel = false;
    let start = 0;
    let end = line.length;
    for (let i = 0; i < end; i++) {
      const ch = line[i];
      if (ch === '\\' && quote) { i++; continue; }
      if (ch === '"') { quote = !quote; continue; }
      if (quote) continue;
      if (ch === '|' && brackets.length === 0) { edgeLabel = !edgeLabel; continue; }
      if (edgeLabel) continue;
      if (ch === '[' || ch === '(' || ch === '{') {
        brackets.push({ '[': ']', '(': ')', '{': '}' }[ch]);
        continue;
      }
      if (ch === brackets[brackets.length - 1]) { brackets.pop(); continue; }
      if (brackets.length) continue;
      if (line.startsWith('%%', i)) {
        if (/^%%\s*\{/.test(line.slice(i))) throw new Error('Mermaid directives are not enabled');
        end = i;
      } else if (ch === ';') {
        result.push(line.slice(start, i).trim());
        start = i + 1;
      }
    }
    result.push(line.slice(start, end).trim());
  }
  return result.filter(Boolean);
}

function limitAppearance(graph) {
  const safeColor = /^(?:#[0-9a-f]{3,8}|[a-z]{1,24})$/i;
  const safeWidth = /^(?:[0-9]|1[0-2])(?:\.\d{1,2})?$/;
  for (const rules of [graph.classDefs, graph.nodeStyles, graph.linkStyles]) {
    for (const [id, rule] of rules) {
      const allowed = {};
      for (const name of ['fill', 'stroke', 'color']) {
        if (safeColor.test(rule[name] || '')) allowed[name] = rule[name];
      }
      if (safeWidth.test(rule['stroke-width'] || '')) allowed['stroke-width'] = rule['stroke-width'];
      if (/^\d{1,2}(?: \d{1,2}){0,5}$/.test(rule['stroke-dasharray'] || '')) {
        allowed['stroke-dasharray'] = rule['stroke-dasharray'];
      }
      rules.set(id, allowed);
    }
  }
}

function renderFlowchart(source) {
  const lines = statements(source);
  if (!lines.length || lines.length > 240 || !/^(?:graph|flowchart)(?:\s+(?:TD|TB|LR|BT|RL))?$/i.test(lines[0])) {
    throw new Error('Unsupported flowchart header');
  }
  if (/^(?:graph|flowchart)$/i.test(lines[0])) lines[0] += ' TD';
  if (lines.some(line => /^(?:click|link|callback)\s/i.test(line))) throw new Error('Interactive flowchart');
  const graph = CodexFlowEngine.parseMermaid(lines.join('\n'));
  if (!graph.nodes.size) throw new Error('Empty flowchart');
  let groups = 0;
  const visitGroups = (list, level) => {
    if (list.length && level > 8) throw new Error('Flowchart nesting limit');
    for (const group of list) {
      if (++groups > 32) throw new Error('Too many flowchart groups');
      visitGroups(group.children, level + 1);
    }
  };
  visitGroups(graph.subgraphs, 1);
  limitAppearance(graph);
  const layout = CodexFlowEngine.layoutGraphSync(graph, { padding: 20 });
  const width = Math.ceil(layout.width);
  const height = Math.ceil(layout.height);
  if (![width, height].every(size => Number.isInteger(size) && size > 0 && size <= 8192) ||
      width * height > 4000000) throw new Error('Flowchart layout is too large');
  // Use static paint attributes. The generated image has no style rules or font imports.
  const svg = CodexFlowEngine.renderSvg(layout, { bg: colors['--bg'], fg: colors['--_text'] }, 'system-ui', true)
    .replace(/<style>[\s\S]*?<\/style>/, '')
    .replace(/^(<svg[^>]+) style="[^"]*">/, '$1 font-family="system-ui, sans-serif">')
    .replace(/((?:fill|stroke)=")var\((--[a-z_-]+)\)"/g, (all, attribute, name) =>
      attribute + (colors[name] || colors['--_text']) + '"');
  if (svg.length > 192000) throw new Error('Flowchart image is too large');
  return { svg, width, height };
}

onmessage = event => {
  let result = null;
  try { result = renderFlowchart(event.data); } catch (_) {}
  postMessage({ result });
};
postMessage({ ready: true });
