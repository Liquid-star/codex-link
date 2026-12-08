'use strict';

(() => {
  if (!window.Worker || !window.IntersectionObserver || !window.DOMParser) return;

  const svgNamespace = 'http://www.w3.org/2000/svg';
  const shapes = new Set(['svg', 'g', 'defs', 'marker', 'rect', 'polygon', 'polyline',
    'path', 'line', 'circle', 'ellipse', 'text', 'tspan']);
  const drawable = new Set(['fill', 'stroke', 'marker-start', 'marker-mid', 'marker-end',
    'filter', 'mask', 'clip-path', 'cursor']);
  const waiting = new Map();
  const cache = new Map();
  let worker, job, timeout, idleTimer;
  let ready = false;
  let unavailable = false;

  const observer = new IntersectionObserver(entries => {
    for (const entry of entries) {
      const record = waiting.get(entry.target);
      if (record) record.visible = entry.isIntersecting;
    }
    flush();
  }, { rootMargin: '220px 0px' });

  function validate(result) {
    if (!result || typeof result.svg !== 'string' || result.svg.length > 192000 ||
        /<!doctype|<\?/i.test(result.svg) ||
        ![result.width, result.height].every(size => Number.isInteger(size) && size > 0 && size <= 8192) ||
        result.width * result.height > 4000000) return false;
    const root = new DOMParser().parseFromString(result.svg, 'image/svg+xml').documentElement;
    if (root.localName !== 'svg' || root.namespaceURI !== svgNamespace) return false;
    for (const element of [root, ...root.querySelectorAll('*')]) {
      if (element.namespaceURI !== svgNamespace || !shapes.has(element.localName)) return false;
      for (const attribute of element.attributes) {
        const name = attribute.localName.toLowerCase();
        if ((attribute.namespaceURI && name !== 'xmlns') || name.startsWith('on') ||
            ['style', 'src', 'href'].includes(name)) return false;
        if (drawable.has(name) && /url\s*\(/i.test(attribute.value) &&
            !/^url\(#[\w-]+\)$/.test(attribute.value)) return false;
      }
    }
    return true;
  }

  function show({ block, heading, pre }, result) {
    if (!result) {
      block.classList.add('flowchart-fallback');
      return;
    }
    const viewport = document.createElement('div');
    viewport.className = 'flowchart-preview';
    viewport.tabIndex = 0;
    viewport.setAttribute('aria-label', '流程图，可滚动查看');
    viewport.hidden = true;
    const image = document.createElement('img');
    image.alt = 'Mermaid 流程图';
    image.width = result.width;
    image.height = result.height;
    image.decoding = 'async';
    const toggle = document.createElement('button');
    toggle.className = 'copy-button flowchart-toggle';
    toggle.type = 'button';
    toggle.textContent = '查看源码';
    toggle.hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
    toggle.onclick = () => {
      const showSource = pre.hidden;
      pre.hidden = !showSource;
      viewport.hidden = showSource;
      toggle.textContent = showSource ? '查看流程图' : '查看源码';
      toggle.setAttribute('aria-expanded', String(showSource));
    };
    const url = URL.createObjectURL(new Blob([result.svg], { type: 'image/svg+xml' }));
    image.onload = () => {
      URL.revokeObjectURL(url);
      if (!block.isConnected) return;
      pre.hidden = true;
      viewport.hidden = false;
      toggle.hidden = false;
      block.classList.add('flowchart-rendered');
    };
    image.onerror = () => {
      URL.revokeObjectURL(url);
      viewport.remove();
      toggle.remove();
      block.classList.add('flowchart-fallback');
    };
    viewport.append(image);
    heading.insertBefore(toggle, heading.lastChild);
    block.insertBefore(viewport, pre);
    image.src = url;
  }

  function forget(record) {
    observer.unobserve(record.block);
    waiting.delete(record.block);
  }

  function endWorker() {
    clearTimeout(timeout);
    clearTimeout(idleTimer);
    worker?.terminate();
    worker = null;
    job = null;
    idleTimer = null;
    ready = false;
  }

  function finish(result) {
    const record = job;
    if (!record) return;
    job = null;
    clearTimeout(timeout);
    forget(record);
    if (cache.size >= 6) cache.delete(cache.keys().next().value);
    cache.set(record.source, result);
    if (record.block.isConnected) show(record, result);
    flush();
  }

  function failed(cold) {
    const record = job;
    endWorker();
    if (cold) unavailable = true;
    if (record) {
      job = record;
      finish(null);
    }
  }

  function send() {
    clearTimeout(timeout);
    timeout = setTimeout(() => failed(false), 6000);
    worker.postMessage(job.source);
  }

  function begin(record) {
    clearTimeout(idleTimer);
    idleTimer = null;
    job = record;
    if (ready) { send(); return; }
    try {
      const next = new Worker('/flowchart-worker.js');
      worker = next;
      next.onmessage = event => {
        if (worker !== next || !job) return;
        if (!ready && event.data?.ready === true) {
          ready = true;
          send();
        } else if (ready) {
          const result = event.data?.result;
          finish(validate(result) ? result : null);
        }
      };
      next.onerror = () => { if (worker === next) failed(!ready); };
      timeout = setTimeout(() => failed(true), 30000);
    } catch (_) {
      failed(true);
    }
  }

  function flush() {
    for (const record of waiting.values()) {
      if (record.block.isConnected) continue;
      if (job === record) endWorker();
      forget(record);
    }
    if (job || document.hidden) return;
    for (const record of waiting.values()) {
      if (!record.visible) continue;
      if (cache.has(record.source) || unavailable) {
        forget(record);
        show(record, cache.get(record.source));
      } else {
        begin(record);
        return;
      }
    }
    if (worker && idleTimer == null) idleTimer = setTimeout(endWorker, 15000);
  }

  window.CodexFlowchart = {
    attach(block, heading, pre, source) {
      if (source.length > 24000) return;
      const header = source.split('\n').map(line => line.trim()).find(line => line && !line.startsWith('%%'));
      if (!header || !/^(?:flowchart|graph)(?=[\s;]|$)/i.test(header)) return;
      const record = { block, heading, pre, source, visible: false };
      block.classList.add('flowchart-block');
      waiting.set(block, record);
      observer.observe(block);
    },
    flush,
    reset() {
      endWorker();
      observer.disconnect();
      waiting.clear();
      cache.clear();
      unavailable = false;
    }
  };
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) endWorker();
    else flush();
  });
  window.addEventListener('pagehide', endWorker);
})();
