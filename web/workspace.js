'use strict';

const workspace = {
  mode: 'recent', width: null, collapsed: new Set(), projectLoad: null, projectHistory: new Map(), search: null,
  searchTimer: null, mention: null, mentionTimer: null, threadPress: null, redrawAfterPress: false, suppressHeldClick: false,
  hosts: [], catalogs: new Map(), hostClosed: new Set(), hostTimer: null, hostLoad: null, primary: null,
  usage: {data: null, error: '', attemptedAt: null, timer: null, pending: null, modal: null}
};
const USAGE_REFRESH_MS = 60000;
const HOST_CATALOG_REFRESH_MS = 45000;

function workspacePreferences(restore = false) {
  if (!state.host && !state.workspaceHost) return;
  const key = state.workspaceHost ? 'codex-link:workspace/sidebar' : 'codex-link:' + state.host.id + ':workspace';
  if (!restore) {
    try {
      localStorage.setItem(key, JSON.stringify({
        mode: workspace.mode, width: workspace.width, collapsed: Array.from(workspace.collapsed),
        hostClosed: Array.from(workspace.hostClosed)
      }));
    } catch (error) {}
    return;
  }
  try {
    const saved = JSON.parse(localStorage.getItem(key) || '{}');
    workspace.mode = saved.mode === 'project' ? 'project' : 'recent';
    workspace.collapsed = new Set(Array.isArray(saved.collapsed) ? saved.collapsed.slice(0, 200) : []);
    workspace.hostClosed = new Set(Array.isArray(saved.hostClosed) ? saved.hostClosed.slice(0, 20) : []);
    workspace.width = typeof saved.width === 'number' && Number.isFinite(saved.width) ? saved.width : null;
    updateSidebarWidth();
    drawThreads();
  } catch (error) {}
}

function updateSidebarWidth(width = workspace.width) {
  const sidebarElement = $('sidebar');
  const min = innerWidth <= 760 ? Math.min(230, innerWidth - 40) : 240;
  const max = Math.max(min, Math.min(620, innerWidth - (innerWidth <= 760 ? 16 : 290)));
  const measured = width ?? (innerWidth <= 760 ? Math.min(310, innerWidth * .85) : 284);
  const effective = Math.min(max, Math.max(min, Math.round(measured)));
  sidebarElement.style.setProperty('--sidebar-width', effective + 'px');
  const handle = $('resize-sidebar');
  handle.setAttribute('aria-valuemin', min);
  handle.setAttribute('aria-valuemax', max);
  handle.setAttribute('aria-valuenow', effective);
  return effective;
}

function initializeWorkspace() {
  // Touch browsers may dispatch the hold's release click to the newly opened dialog.
  window.addEventListener('pointerdown', () => { workspace.suppressHeldClick = false; }, true);
  window.addEventListener('click', event => {
    if (!workspace.suppressHeldClick || event.detail === 0) return;
    workspace.suppressHeldClick = false;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  const resizer = $('resize-sidebar');
  const position = event => updateSidebarWidth(event.clientX);
  resizer.onpointerdown = event => {
    if (event.button !== 0) return;
    event.preventDefault();
    resizer.setPointerCapture(event.pointerId);
    $('sidebar').classList.add('resizing');
    $('resize-sidebar').focus();
  };
  resizer.onpointermove = event => {
    if (resizer.hasPointerCapture(event.pointerId)) workspace.width = position(event);
  };
  resizer.onlostpointercapture = () => {
    $('sidebar').classList.remove('resizing');
    workspacePreferences();
  };
  resizer.onkeydown = event => {
    const steps = {ArrowLeft: -20, ArrowRight: 20, Home: -1000, End: 1000};
    if (!(event.key in steps)) return;
    event.preventDefault();
    workspace.width = updateSidebarWidth($('sidebar').getBoundingClientRect().width + steps[event.key]);
    workspacePreferences();
  };
  resizer.ondblclick = () => {
    workspace.width = null;
    updateSidebarWidth();
    workspacePreferences();
  };
  window.addEventListener('resize', () => updateSidebarWidth());
  $('sidebar-recent').onclick = () => setSidebarMode('recent');
  $('sidebar-projects').onclick = () => setSidebarMode('project');
  $('refresh-threads').onclick = () => {
    if (state.workspaceHost) refreshHostWorkspace(true);
    if (state.workspaceReady) loadThreads();
  };
  $('search').oninput = queueSidebarSearch;
  $('load-more').onclick = () => workspace.search ? runSidebarSearch(true) : loadThreads(true);
  $('open-thread-actions').onclick = () => threadMenu({
    id: state.threadId, title: state.snapshot?.title || $('thread-title').textContent
  });
  $('open-usage').onclick = openUsage;
  document.addEventListener('visibilitychange', () => refreshUsage());
  $('open-project-files').onclick = () => browseProject(state.threadId);
  $('open-mentions').onclick = openMentionPicker;
  $('pending-requests').onclick = () => {
    const requests = $('requests');
    (requests.firstElementChild || requests).scrollIntoView({block: 'start'});
  };
  $('add-image').onclick = openImageOptions;
  $('message').addEventListener('compositionend', updateMention);
  $('message').addEventListener('click', updateMention);
  $('message').addEventListener('blur', () => setTimeout(() => {
    if (document.activeElement !== $('message') && !$('mention-popup').contains(document.activeElement)) closeMention();
  }, 100));

  function fileDrag(event) {
    const transfer = event.dataTransfer;
    return !!transfer && (Array.from(transfer.types || []).includes('Files') ||
      Array.from(transfer.items || []).some(item => item.kind === 'file') || !!transfer.files?.length);
  }
  const main = $('composer-wrap').closest('main');
  window.addEventListener('dragover', event => {
    if (!fileDrag(event)) return;
    event.preventDefault();
    const canDrop = !!state.snapshot?.live && !state.retired && !state.busy && !state.uploading && main.contains(event.target);
    event.dataTransfer.dropEffect = canDrop ? 'copy' : 'none';
    $('composer').classList.toggle('drag-ready', canDrop);
  });
  main.addEventListener('dragleave', event => {
    if (!main.contains(event.relatedTarget)) $('composer').classList.remove('drag-ready');
  });
  window.addEventListener('drop', event => {
    $('composer').classList.remove('drag-ready');
    if (!fileDrag(event)) return;
    event.preventDefault();
    if (!main.contains(event.target)) return;
    const items = Array.from(event.dataTransfer.items || []).filter(item => item.kind === 'file');
    const files = Array.from(event.dataTransfer.files).filter((_, index) => !items[index]?.webkitGetAsEntry?.()?.isDirectory);
    if (files.length) uploadAttachments(files);
    else if (items.length) toast('请拖入文件');
  });
}

async function loadWorkspaceProjects() {
  if (workspace.projectLoad) return workspace.projectLoad;
  workspace.projectLoad = api('/api/projects').then(data => {
    state.projects = data.projects || [];
    state.models = data.models || [];
    drawThreads();
    return state.projects;
  }).finally(() => { workspace.projectLoad = null; });
  return workspace.projectLoad;
}

async function initializeHostWorkspace() {
  const params = new URLSearchParams(location.search || '');
  const selected = params.get('linkHost');
  if (!selected || !/^[a-z][a-z0-9_-]{0,39}$/.test(selected)) return;
  const data = await api('/workspace/hosts', {timeoutMs: 5000});
  if (!data.hosts?.some(host => host.id === selected)) throw Error('此主机配置已变化，请重新打开工作台');
  state.workspaceHost = selected;
  const thread = params.get('thread');
  if (/^[a-f\d-]{36}$/i.test(thread || '')) state.requestedThread = thread;
  workspace.primary = data.primary;
  updateHostWorkspace(data);
  workspacePreferences(true);
  if (!state.workspaceReady) {
    $('thread-title').textContent = workspace.hosts.find(host => host.id === selected).label;
    $('thread-path').textContent = '正在等待这台电脑 · 可查看其他主机';
  }
  refreshPassiveCatalogs();
  workspace.hostTimer = setTimeout(refreshHostWorkspace, 5000);
}

function updateHostWorkspace(data) {
  if (JSON.stringify(data.hosts) === JSON.stringify(workspace.hosts)) return true;
  const current = workspace.hosts.find(host => host.id === state.workspaceHost);
  workspace.hosts = data.hosts;
  const next = workspace.hosts.find(host => host.id === state.workspaceHost);
  state.workspaceReady = next?.status === 'online';
  state.workspaceReadOnly = !!next?.readOnly;
  $('host-name').textContent = next?.label || '主机工作台';
  $('connection-label').textContent = '已连接 ' + workspace.hosts.filter(host => host.status === 'online').length + ' 台主机';
  $('connection-dot').classList.toggle('offline', !state.workspaceReady);
  if (state.workspaceReady && current && (current.status !== 'online' || current.generation !== next.generation)) {
    saveDraft();
    const params = new URLSearchParams({linkHost: state.workspaceHost});
    const thread = state.threadId || state.requestedThread;
    if (thread) params.set('thread', thread);
    location.replace('/?' + params);
    return false;
  }
  if (!state.workspaceReady) state.eventSource?.close();
  updateComposer();
  drawThreads();
  return true;
}

async function refreshHostWorkspace(force = false) {
  if (!state.workspaceHost || state.retired || workspace.hostLoad) return;
  clearTimeout(workspace.hostTimer);
  if (document.hidden) return;
  workspace.hostLoad = api('/workspace/hosts', {timeoutMs: 5000}).then(data => {
    if (!state.retired && updateHostWorkspace(data)) refreshPassiveCatalogs(force);
  }).catch(() => {}).finally(() => {
    workspace.hostLoad = null;
    workspace.hostTimer = setTimeout(refreshHostWorkspace, 5000);
  });
  return workspace.hostLoad;
}

function catalogForHost(id) {
  if (!workspace.catalogs.has(id)) {
    let saved = [];
    try { saved = JSON.parse(sessionStorage.getItem('codex-catalog:' + id) || '[]'); } catch (error) {}
    workspace.catalogs.set(id, {threads: Array.isArray(saved) ? saved.slice(0, 30) : [], cursor: null,
      readAt: 0, pending: false, search: null, projects: [], projectReadAt: 0, projectLoading: false});
  }
  return workspace.catalogs.get(id);
}

function saveHostCatalog(id, threads) {
  try { sessionStorage.setItem('codex-catalog:' + id, JSON.stringify(threads.slice(0, 30))); } catch (error) {}
}

function refreshPassiveCatalogs(force = false) {
  const query = $('search').value.trim().slice(0, 160).toLocaleLowerCase();
  for (const host of workspace.hosts) {
    if (host.id === state.workspaceHost || host.status !== 'online') continue;
    const catalog = catalogForHost(host.id);
    if (workspace.mode === 'project' && (force || catalog.projectGeneration !== host.generation ||
        Date.now() - catalog.projectReadAt >= HOST_CATALOG_REFRESH_MS)) loadHostProjects(host);
    if (query) {
      if (force || catalog.search?.query !== query) loadHostCatalog(host, query);
    } else if (force || catalog.generation !== host.generation || Date.now() - catalog.readAt >= HOST_CATALOG_REFRESH_MS) {
      loadHostCatalog(host);
    }
  }
}

async function loadHostProjects(host) {
  const catalog = catalogForHost(host.id);
  if (catalog.projectLoading) return;
  catalog.projectLoading = true;
  catalog.projectGeneration = host.generation;
  catalog.projectReadAt = Date.now();
  try {
    const data = await api('/api/projects', {host: host.id, timeoutMs: 15000});
    const current = workspace.hosts.find(item => item.id === host.id);
    if (current?.status !== 'online' || current.generation !== host.generation || state.retired) return;
    catalog.projects = Array.isArray(data.projects) ? data.projects : [];
    if (workspace.mode === 'project') drawThreads();
  } catch (error) {
    // Keep the last available project labels and retry on the next refresh.
  } finally {
    catalog.projectLoading = false;
  }
}

async function loadHostCatalog(host, query = '', more = false) {
  const catalog = catalogForHost(host.id);
  if (query && catalog.search?.query !== query) catalog.search = {query, threads: [], cursor: null};
  const slot = query ? catalog.search : catalog;
  if (slot.pending || more && !slot.cursor) return;
  slot.pending = true;
  const params = new URLSearchParams();
  if (query) params.set('q', query);
  if (more) params.set('cursor', slot.cursor);
  try {
    const endpoint = query ? '/api/thread-search' : '/api/threads';
    const data = await api(endpoint + '?' + params, {host: host.id, timeoutMs: 15000});
    if (workspace.hosts.find(item => item.id === host.id)?.generation !== host.generation) return;
    const incoming = (data.threads || []).filter(thread => /^[a-f\d-]{36}$/i.test(thread?.id || ''));
    slot.threads = Array.from(new Map([...(more ? slot.threads : []), ...incoming].map(thread => [thread.id, thread])).values());
    slot.cursor = data.nextCursor;
    slot.error = '';
    if (!query) {
      catalog.generation = host.generation;
      catalog.readAt = Date.now();
      saveHostCatalog(host.id, catalog.threads);
    }
  } catch (error) {
    slot.error = error.message || '会话列表暂时不可用';
    if (!query) {
      catalog.generation = host.generation;
      catalog.readAt = Date.now();
    }
  } finally {
    slot.pending = false;
    drawThreads();
  }
}

function openHostThread(host, thread) {
  if (!host || host === state.workspaceHost) return selectThread(thread);
  saveDraft();
  state.eventSource?.close();
  location.assign('/?' + new URLSearchParams({linkHost: host, thread}));
}

function setSidebarMode(mode) {
  workspace.mode = mode;
  workspacePreferences();
  drawThreads();
  if (mode !== 'project') return;
  if (state.workspaceReady) loadWorkspaceProjects().catch(error => toast(error.message));
  if (state.workspaceHost) refreshPassiveCatalogs();
}

function projectPath(path) {
  const value = String(path || '');
  return /^(?:[a-z]:[\\/]|\\\\)/i.test(value) ? value.replace(/\\/g, '/') : value;
}

function projectForThread(thread, projects = state.projects) {
  const byId = thread.projectId && projects.find(project => project.projectId === thread.projectId);
  if (byId) return byId;
  if (!thread.cwd) return;
  const directory = projectPath(thread.cwd);
  const normalize = value => (/^(?:[a-z]:\/|\/\/)/i.test(directory) ? value.toLowerCase() : value).replace(/\/+$/, '');
  const cwd = normalize(directory);
  let match, matchLength = -1;
  for (const project of projects) {
    if (!project.path) continue;
    const root = normalize(projectPath(project.path));
    if (root.length > matchLength && (cwd === root || cwd.startsWith(root + '/'))) {
      match = project;
      matchLength = root.length;
    }
  }
  return match;
}

function projectGroups(threads, query, projects) {
  const groups = new Map();
  for (const thread of threads) {
    const project = projectForThread(thread, projects);
    const id = project?.projectId || thread.projectId || 'unassigned';
    if (!groups.has(id)) groups.set(id, {
      id, name: project?.label || (id === 'unassigned' ? '未分组' : basename(projectPath(project?.path || thread.cwd)) || '项目'),
      project, threads: []
    });
    groups.get(id).threads.push(thread);
  }
  for (const project of projects) {
    const id = project.projectId;
    if (groups.has(id)) continue;
    if (query && ![project.label, project.path].some(value => String(value || '').toLocaleLowerCase().includes(query))) continue;
    groups.set(id, {id, name: project.label || basename(projectPath(project.path)) || '项目', project, threads: []});
  }
  return Array.from(groups.values());
}

function revealSidebarProject(projectId) {
  const key = state.workspaceHost ? state.workspaceHost + '/' + projectId : projectId;
  if (workspace.collapsed.delete(key)) workspacePreferences();
}

function statusOfThread(status) {
  const flags = status?.activeFlags || [];
  if (flags.includes('waitingOnUserInput')) return '待回答';
  if (flags.includes('waitingOnApproval')) return '待确认';
  return ['active', 'running', 'inProgress'].includes(runtimeType(status)) ? '进行中' : '';
}

function threadRow(thread, host = state.workspaceHost) {
  const currentHost = !state.workspaceHost || state.workspaceHost === host;
  const selected = currentHost && thread.id === state.threadId;
  const actionsAllowed = currentHost && state.workspaceReady && !state.workspaceReadOnly;
  const row = node('div', 'thread-entry' + (selected ? ' selected' : ''));
  const open = node('button', 'thread-row' + (selected ? ' selected' : ''));
  open.dataset.threadId = thread.id;
  if (host) open.dataset.host = host;
  open.title = titleOf(thread);
  if (selected) open.setAttribute('aria-current', 'page');
  const name = node('div', 'thread-name', titleOf(thread));
  const meta = node('div', 'thread-meta');
  const status = thread.waiting === 'question' ? '待回答' : thread.waiting ? '待确认' : statusOfThread(thread.status);
  meta.append(node('span', status ? 'thread-status' : '', status || basename(projectPath(thread.cwd))),
    node('span', '', relativeTime(thread.updatedAt)));
  open.append(name, meta);
  const menu = () => threadMenu(thread, actionsAllowed);
  let press, held = false;
  const cancel = () => {
    if (!press) return;
    clearTimeout(press.timer);
    if (workspace.threadPress === press) {
      workspace.threadPress = null;
      if (workspace.redrawAfterPress) {
        workspace.redrawAfterPress = false;
        requestAnimationFrame(drawThreads);
      }
    }
    press = null;
  };
  const hold = () => {
    cancel();
    if (!open.isConnected) return;
    held = true;
    workspace.suppressHeldClick = true;
    menu();
  };
  open.onpointerdown = event => {
    if (event.button !== 0 || event.isPrimary === false) return;
    cancel();
    held = false;
    press = {id: event.pointerId, x: event.clientX, y: event.clientY, timer: setTimeout(hold, 500)};
    workspace.threadPress = press;
  };
  open.onpointermove = event => {
    if (press?.id === event.pointerId && Math.hypot(event.clientX - press.x, event.clientY - press.y) > 10) cancel();
  };
  open.onpointerup = open.onpointercancel = open.onpointerleave = event => {
    if (press?.id === event.pointerId) cancel();
  };
  open.oncontextmenu = event => {
    event.preventDefault();
    if (press) hold();
    else if (!held && event.pointerType !== 'touch' && !event.sourceCapabilities?.firesTouchEvents) menu();
  };
  open.onclick = event => {
    if (!held || event.detail === 0) openHostThread(host, thread.id);
  };
  row.append(open);
  const actions = node('button', 'thread-actions icon-button', '⋯');
  actions.setAttribute('aria-label', titleOf(thread) + '的操作');
  actions.title = '会话操作';
  actions.onclick = menu;
  row.append(actions);
  return row;
}

function projectCatalogGeneration(host) {
  return host
    ? workspace.hosts.find(item => item.id === host && item.status === 'online')?.generation
    : state.workspaceReady ? state.session?.instance : null;
}

async function loadProjectHistory(group, projects, host, key, startCursor) {
  if (state.retired) return;
  const generation = projectCatalogGeneration(host);
  let history = workspace.projectHistory.get(key);
  if (!history || (generation != null && history.generation !== generation)) {
    history = {host, generation, threads: [], cursor: startCursor, pending: false, finished: false, error: ''};
    workspace.projectHistory.set(key, history);
  }
  if (history.pending || history.finished) return;
  if (generation == null) {
    history.error = '等待主机连接';
    drawThreads();
    return;
  }
  const active = () => !state.retired && projectCatalogGeneration(host) === generation &&
    workspace.projectHistory.get(key) === history;
  const known = new Set([...group.threads, ...history.threads].map(thread => thread.id));
  history.pending = true;
  history.error = '';
  drawThreads();
  try {
    // Keep a tap bounded when older chats are spread across many global pages.
    const deadline = Date.now() + 15000;
    for (let page = 0; page < 4 && !history.finished && !workspace.collapsed.has(key); page++) {
      const timeoutMs = deadline - Date.now();
      if (timeoutMs <= 0 || !active()) break;
      const cursor = history.cursor;
      const path = '/api/threads' + (cursor ? '?cursor=' + encodeURIComponent(cursor) : '');
      const data = await api(path, {host, timeoutMs});
      if (!active()) return;
      const before = history.threads.length;
      for (const thread of data.threads || []) {
        if (!/^[a-f0-9-]{36}$/i.test(thread?.id || '') || known.has(thread.id)) continue;
        if (projectForThread(thread, projects)?.projectId !== group.id) continue;
        history.threads.push(thread);
        known.add(thread.id);
      }
      history.cursor = data.nextCursor;
      history.finished = !history.cursor || history.cursor === cursor;
      if (history.threads.length > before) break;
    }
  } catch (error) {
    if (active()) history.error = error.message || '暂时无法读取项目会话';
  } finally {
    history.pending = false;
    if (workspace.projectHistory.get(key) === history) drawThreads();
  }
}

function appendThreadGroups(fragment, threads, query, projects, {host = state.workspaceHost, canCreate = false, cursor} = {}) {
  if (workspace.mode === 'project') {
    for (const group of projectGroups(threads, query, projects)) {
      const collapseKey = host ? host + '/' + group.id : group.id;
      const history = query ? null : workspace.projectHistory.get(collapseKey);
      const generation = history ? projectCatalogGeneration(host) : null;
      const reconnected = generation != null && generation !== history.generation;
      const loadHistory = () => loadProjectHistory(group, projects, host, collapseKey, cursor);
      const collapsed = !query && (workspace.collapsed.has(collapseKey) || (!group.threads.length && !history));
      const section = node('section', 'project-group');
      const heading = node('div', 'project-heading');
      const canToggle = !query && (group.threads.length > 0 || !!group.project);
      const label = node(canToggle ? 'button' : 'span', 'project-toggle');
      label.append(node('span', 'project-name', group.name));
      if (canToggle) {
        label.type = 'button';
        label.setAttribute('aria-expanded', !collapsed);
        label.append(node('span', 'project-indicator', collapsed ? '›' : '⌄'));
        label.onclick = () => {
          if (collapsed) workspace.collapsed.delete(collapseKey);
          else workspace.collapsed.add(collapseKey);
          workspacePreferences();
          if (collapsed && group.project && ((!history && !group.threads.length) || history?.error || reconnected))
            return loadHistory();
          drawThreads();
        };
      }
      heading.append(label);
      if (group.project && canCreate) {
        const create = node('button', 'project-create', '＋');
        create.type = 'button';
        create.setAttribute('aria-label', '在「' + group.name + '」中新建会话');
        create.title = '在此项目中新建会话';
        create.onclick = () => newChat(group.project.projectId);
        heading.append(create);
      }
      section.append(heading);
      if (!collapsed) {
        const listed = new Set(group.threads.map(thread => thread.id));
        const older = history?.threads.filter(thread => !listed.has(thread.id)) || [];
        for (const thread of [...group.threads, ...older]) section.append(threadRow(thread, host));
        if (history && !reconnected) {
          if (history.pending || history.error || (history.finished && !group.threads.length && !older.length)) {
            const hint = node('div', 'list-empty', history.pending ? '正在查找项目会话…'
              : history.error || '此项目暂无会话');
            hint.setAttribute('role', 'status');
            section.append(hint);
          }
        }
        if (!query && group.project && (reconnected || (history ? !history.pending && !history.finished : !!cursor))) {
          const more = node('button', 'text-button host-more', history?.error ? '重试读取项目会话'
            : group.threads.length || older.length ? '加载本项目更早会话' : '继续查找项目会话');
          more.type = 'button';
          more.onclick = loadHistory;
          section.append(more);
        }
      }
      fragment.append(section);
    }
  } else {
    for (const thread of threads) fragment.append(threadRow(thread, host));
  }
}

function appendCurrentThreads(fragment, threads, query, listing) {
  appendThreadGroups(fragment, threads, query, state.projects, {
    canCreate: state.workspaceReady && !state.workspaceReadOnly, cursor: state.cursor
  });
  if (!fragment.childNodes.length || listing?.error) {
    const empty = listing?.error || (listing?.loading ? '正在搜索会话…'
      : query ? '这页没有匹配的会话' : '还没有会话，开始一件新工作吧。');
    fragment.append(node('div', 'list-empty', empty));
  }
}

function appendHostFolder(fragment, host, currentThreads, query, listing) {
  const section = node('section', 'host-folder');
  section.dataset.host = host.id;
  const title = node('button', 'host-folder-title');
  const collapsed = !query && workspace.hostClosed.has(host.id);
  const current = host.id === state.workspaceHost;
  const otherStatus = {connecting: '连接中', disabled: '已停用', offline: '离线'};
  const label = host.status === 'online' ? (host.readOnly ? '只读' : '在线') : otherStatus[host.status] || '离线';
  title.type = 'button';
  title.setAttribute('aria-expanded', !collapsed);
  title.append(node('span', 'project-indicator', collapsed ? '›' : '⌄'),
    node('span', 'host-folder-name', host.label), node('span', 'host-folder-status', label));
  title.onclick = () => {
    if (query) return;
    if (collapsed) workspace.hostClosed.delete(host.id);
    else workspace.hostClosed.add(host.id);
    workspacePreferences();
    drawThreads();
  };
  section.append(title);
  fragment.append(section);
  if (collapsed) return;

  const body = node('div', 'host-folder-body');
  section.append(body);
  if (current && state.session) {
    appendCurrentThreads(body, currentThreads, query, listing);
    return;
  }
  const catalog = catalogForHost(host.id);
  const slot = query ? (catalog.search?.query === query ? catalog.search : null) : catalog;
  const rows = slot?.threads || [];
  appendThreadGroups(body, rows, query, catalog.projects, {
    host: host.id, cursor: catalog.generation === host.generation ? slot?.cursor : null
  });
  if (!body.childNodes.length || slot?.error) {
    body.append(node('div', 'list-empty', slot?.error || (slot?.pending ? '正在读取会话…'
      : host.status === 'disabled' ? '可在连接设置中启用'
      : host.status !== 'online' ? '等待主机连接' : query ? '没有匹配的会话' : '还没有会话')));
  }
  if (slot?.cursor && host.status === 'online') {
    const more = node('button', 'text-button host-more', '加载更早会话');
    more.disabled = !!slot.pending;
    more.onclick = () => loadHostCatalog(host, query, true);
    body.append(more);
  }
}

function renderWorkspaceThreads() {
  // Retain the pressed button while catalog or live updates redraw the sidebar.
  if (workspace.threadPress) { workspace.redrawAfterPress = true; return; }
  const query = $('search').value.trim().slice(0, 160).toLocaleLowerCase();
  const listing = workspace.search?.query === query ? workspace.search : null;
  const loaded = state.threads.filter(thread => !query || [thread.title, thread.cwd, projectForThread(thread)?.label]
    .some(value => String(value || '').toLocaleLowerCase().includes(query)));
  const threads = listing?.items ? listing.items : loaded;
  const fragment = document.createDocumentFragment();
  $('sidebar-recent').setAttribute('aria-pressed', workspace.mode === 'recent');
  $('sidebar-projects').setAttribute('aria-pressed', workspace.mode === 'project');
  if (state.workspaceHost) {
    for (const host of workspace.hosts) appendHostFolder(fragment, host, threads, query, listing);
  } else appendCurrentThreads(fragment, threads, query, listing);
  const list = $('thread-list');
  const offset = list.scrollTop;
  list.replaceChildren(fragment);
  list.scrollTop = offset;
  $('load-more').textContent = listing?.cursor ? '继续搜索更早会话' : listing?.error ? '重试搜索' : '加载更早的会话';
  $('load-more').disabled = !!listing?.loading;
  show('load-more', query ? !!(listing?.cursor || listing?.error) : !!state.cursor);
}

function queueSidebarSearch() {
  clearTimeout(workspace.searchTimer);
  workspace.search?.controller?.abort();
  const query = $('search').value.trim().slice(0, 160).toLocaleLowerCase();
  workspace.search = query ? {query, items: null, cursor: null, loading: true} : null;
  drawThreads();
  if (query) workspace.searchTimer = setTimeout(() => {
    if (state.session) runSidebarSearch(false);
    if (state.workspaceHost) refreshPassiveCatalogs();
  }, 250);
}

async function runSidebarSearch(more) {
  const search = workspace.search;
  if (!search || search.controller) return;
  search.loading = true;
  search.error = null;
  const controller = new AbortController();
  search.controller = controller;
  const suffix = more && search.cursor ? '&cursor=' + encodeURIComponent(search.cursor) : '';
  try {
    const data = await api('/api/thread-search?q=' + encodeURIComponent(search.query) + suffix, {signal: controller.signal});
    if (search !== workspace.search || controller.signal.aborted) return;
    search.items = Array.from(new Map([...(more ? search.items || [] : []), ...(data.threads || [])]
      .map(thread => [thread.id, thread])).values());
    search.cursor = data.nextCursor;
  } catch (error) {
    if (!controller.signal.aborted) search.error = error.message;
  } finally {
    search.controller = null;
    search.loading = false;
    if (search === workspace.search) drawThreads();
  }
}

function threadMenu(thread, actionsAllowed = state.workspaceReady && !state.workspaceReadOnly) {
  if (!thread.id) return;
  openModal('会话操作', body => {
    body.append(node('p', 'workspace-modal-title', titleOf(thread)));
    const actions = node('div', 'workspace-menu');
    const options = [['复制名称和会话 ID', () => copyThreadDetails(thread, body)]];
    if (actionsAllowed) options.push(
      ['重命名', () => renameThread(thread)],
      ['分叉会话', () => forkConversation(thread)],
      ['浏览电脑项目文件', () => browseProject(thread.id)]
    );
    if (actionsAllowed && thread.id === state.threadId && sitePreviewSupported()) {
      options.push(['打开电脑网页', enterWebsite]);
    }
    for (const [title, action] of options) {
      const button = node('button', 'secondary-button', title);
      button.onclick = action;
      actions.append(button);
    }
    body.append(actions);
  });
}

async function copyThreadDetails(thread, body) {
  const text = titleOf(thread) + '\nCodex 会话 ID：' + thread.id;
  const epoch = state.modalEpoch;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      if (state.modalEpoch === epoch) { closeModal(); toast('已复制会话名称和 ID'); }
      return;
    }
  } catch (error) {}
  if (state.modalEpoch !== epoch) return;
  const input = node('textarea');
  input.readOnly = true;
  input.value = text;
  body.replaceChildren(field('选择并复制会话详情', input));
  input.focus({preventScroll: true});
  input.select();
  try {
    if (document.execCommand?.('copy')) { closeModal(); toast('已复制会话名称和 ID'); }
  } catch (error) {}
}

function renameThread(thread) {
  openModal('重命名会话', body => {
    const form = node('form');
    const input = node('input');
    input.required = true;
    input.maxLength = 60;
    input.value = titleOf(thread);
    const submit = node('button', 'primary-button', '保存名称');
    submit.type = 'submit';
    const error = node('div', 'modal-error');
    form.append(field('新名称', input), error, submit);
    const epoch = state.modalEpoch;
    form.onsubmit = async event => {
      event.preventDefault();
      if (!input.value.trim()) return;
      submit.disabled = true;
      const result = await mutate({kind: 'rename', threadId: thread.id, title: input.value.trim()}, value => {
        if (state.modalEpoch === epoch) closeModal();
        applyThreadRename(value);
      });
      if (!result) {
        submit.disabled = false;
        error.textContent = $('notice').textContent;
      }
    };
    body.append(form);
    requestAnimationFrame(() => { if (epoch === state.modalEpoch) { input.focus(); input.select(); } });
  });
}

function applyThreadRename(value) {
  if (typeof value.title !== 'string') return;
  const known = [...state.threads, ...(workspace.search?.items || [])];
  for (const history of workspace.projectHistory.values()) {
    if (history.host === state.workspaceHost) known.push(...history.threads);
  }
  for (const chat of known) if (chat.id === value.threadId) chat.title = value.title;
  if (state.threadId === value.threadId) $('thread-title').textContent = value.title;
  drawThreads();
  loadThreads();
  toast('会话名称已更新');
}

function forkConversation(thread) {
  openModal('分叉会话', body => {
    body.append(node('p', 'workspace-modal-title', titleOf(thread)));
    body.append(node('p', 'field-hint', '沿用历史，在同一个项目目录创建独立会话。'));
    const submit = node('button', 'primary-button', '创建分叉');
    const error = node('div', 'modal-error');
    const epoch = state.modalEpoch;
    submit.onclick = async () => {
      submit.disabled = true;
      const result = await mutate({kind: 'fork', threadId: thread.id}, value => {
        if (state.modalEpoch === epoch) closeModal();
        loadThreads();
        selectThread(value.threadId);
      });
      if (!result) {
        submit.disabled = false;
        error.textContent = $('notice').textContent;
      }
    };
    body.append(error, submit);
  });
}

function usageWindowName(minutes) {
  if (minutes === 10080) return '每周';
  if (!minutes) return '用量窗口';
  if (minutes % 1440 === 0) return minutes / 1440 + ' 天';
  if (minutes % 60 === 0) return minutes / 60 + ' 小时';
  return minutes + ' 分钟';
}

function drawUsage() {
  const usage = workspace.usage, data = usage.data, windows = data?.windows || [];
  const codex = windows.filter(value => value.name?.toLowerCase() === 'codex');
  const headline = (codex.length ? codex : windows).slice(0, 2);
  const stale = !!(data?.stale || usage.error);
  const status = windows.length
    ? (stale ? '上次读数 · ' : '更新于 ') + new Date(data.asOf * 1000).toLocaleTimeString('zh-CN')
    : usage.error || (data ? '电脑端暂未提供此账号的额度读数' : '正在读取电脑端额度…');
  const display = headline.length
    ? headline.map(value => usageWindowName(value.windowMinutes) + ' ' + Math.round(value.remainingPercent) + '%').join(' · ')
    : usage.error ? '暂不可用' : data ? '暂无读数' : '读取中…';
  const summary = $('quota-summary');
  if (summary.textContent !== display) summary.textContent = display;
  $('quota-stale').hidden = !(stale && windows.length);
  $('open-usage').title = status;

  const modal = usage.modal;
  if (!modal) return;
  if (modal.epoch !== state.modalEpoch) { usage.modal = null; return; }
  modal.refresh.disabled = !!usage.pending;
  modal.status.textContent = status;
  if (modal.drawn === data) return;
  modal.drawn = data;
  modal.values.replaceChildren();
  for (const value of windows) {
    const card = node('div', 'usage-window');
    const label = (value.name && value.name.toLowerCase() !== 'codex' ? value.name + ' · ' : '') + usageWindowName(value.windowMinutes);
    const progress = node('progress');
    progress.max = 100;
    progress.value = Math.round(value.remainingPercent);
    progress.setAttribute('aria-label', label + '剩余额度');
    card.append(node('strong', '', label), node('span', 'usage-percent', '剩余 ' + progress.value + '%'), progress);
    if (value.resetsAt) card.append(node('small', '', '重置时间 · ' +
      new Date(value.resetsAt * 1000).toLocaleString('zh-CN', {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'})));
    modal.values.append(card);
  }
}

function refreshUsage(force = false) {
  const usage = workspace.usage;
  clearTimeout(usage.timer);
  usage.timer = null;
  if (!state.session || state.retired || document.hidden) return;
  if (usage.pending) return usage.pending;
  const delay = usage.attemptedAt === null ? 0 : USAGE_REFRESH_MS - (Date.now() - usage.attemptedAt);
  if (!force && delay > 0) {
    usage.timer = setTimeout(refreshUsage, delay);
    return;
  }
  usage.attemptedAt = Date.now();
  usage.pending = api('/api/usage' + (force ? '?refresh=1' : '')).then(data => {
    usage.data = data;
    usage.error = '';
  }).catch(error => {
    usage.error = error.message || '额度暂不可用';
  }).finally(() => {
    usage.pending = null;
    if (state.retired) return;
    drawUsage();
    refreshUsage();
  });
  drawUsage();
  return usage.pending;
}

function openUsage() {
  sidebar(false);
  openModal('Codex 额度', body => {
    const values = node('div', 'usage-values');
    const status = node('p', 'field-hint');
    status.setAttribute('role', 'status');
    const refresh = node('button', 'secondary-button', '刷新额度');
    refresh.onclick = () => refreshUsage(true);
    workspace.usage.modal = {values, status, refresh, epoch: state.modalEpoch};
    body.append(values, status, refresh);
    drawUsage();
    refreshUsage();
  });
}

function projectFileUrl(thread, path, endpoint = '/api/media') {
  return hostPath(endpoint + '?' + new URLSearchParams({thread, path, project: '1'}));
}

function browseProject(thread, directory = '') {
  if (!thread) return;
  openModal('电脑项目文件', body => {
    const bust = node('div', 'file-breadcrumbs');
    const list = node('div', 'workspace-files');
    const status = node('p', 'field-hint');
    status.setAttribute('role', 'status');
    const more = node('button', 'secondary-button hidden', '加载更多文件');
    const epoch = state.modalEpoch;
    let sequence = 0;
    let cursor = null;
    let current = directory;
    async function load(path, append = false) {
      const request = ++sequence;
      const params = new URLSearchParams({thread, directory: path});
      if (append && cursor) params.set('cursor', cursor);
      if (!append) {
        list.replaceChildren();
        more.classList.add('hidden');
      }
      status.textContent = '正在读取电脑目录…';
      more.disabled = true;
      try {
        const data = await api('/api/files?' + params);
        if (request !== sequence || state.modalEpoch !== epoch) return;
        current = data.directory;
        cursor = data.nextCursor;
        bust.replaceChildren();
        for (const [index, name] of [data.root, ...current.split('/').filter(Boolean)].entries()) {
          const segment = node('button', 'text-button', name);
          segment.disabled = index === (current ? current.split('/').length : 0);
          segment.onclick = () => load(current.split('/').slice(0, index).join('/'));
          bust.append(segment);
        }
        for (const item of data.entries) {
          const relative = [current, item.name].filter(Boolean).join('/');
          const row = node('div', 'workspace-file');
          const open = node('button', 'workspace-file-name', (item.kind === 'directory' ? '▸  ' : '') + item.name);
          open.onclick = () => item.kind === 'directory' ? load(relative)
            : projectFileDetails(thread, relative, item, current);
          row.append(open);
          if (item.bytes !== undefined) row.append(node('small', '', fileSize(item.bytes)));
          list.append(row);
        }
        status.textContent = list.childNodes.length ? '' : '这个目录是空的';
        more.textContent = '加载更多文件';
        more.classList.toggle('hidden', !cursor);
        more.onclick = () => load(current, true);
      } catch (error) {
        if (request !== sequence || state.modalEpoch !== epoch) return;
        status.textContent = error.message;
        more.textContent = '重试';
        more.classList.remove('hidden');
        more.onclick = () => load(path, append);
      } finally {
        if (request === sequence) more.disabled = false;
      }
    }
    body.append(bust, status, list, more);
    load(directory);
  });
}

function fileSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

function projectFileDetails(thread, path, item, directory) {
  const url = projectFileUrl(thread, path);
  openModal(item.name, body => {
    const back = node('button', 'text-button', '‹ 返回目录');
    back.onclick = () => browseProject(thread, directory);
    const actions = node('div', 'file-actions');
    actions.append(downloadLink(url + '&download=1', item.name, '下载文件'));
    if (thread === state.threadId && state.snapshot?.live) {
      const attach = node('button', 'primary-button', '加入消息');
      attach.onclick = () => {
        if (state.threadId !== thread || !state.snapshot?.live) return;
        if (state.projectFiles.some(file => file.path === path)) { closeModal(); return; }
        if (state.uploading) { toast('附件正在上传，请稍后添加'); return; }
        if (state.projectFiles.length + state.uploadedFiles.length >= 8) { toast('每条消息最多附加 8 个文件'); return; }
        state.projectFiles.push({path, name: item.name});
        saveDraft();
        drawImages();
        updateComposer();
        closeModal();
        $('message').focus();
      };
      actions.append(attach);
    }
    if (item.kind === 'pdf') {
      const preview = node('button', 'secondary-button', '查看 PDF');
      preview.onclick = () => openPdf(url, item.name, () => projectFileDetails(thread, path, item, directory));
      actions.prepend(preview);
    } else if (isHtmlFile(item.name)) {
      const preview = node('button', 'secondary-button', '查看 HTML');
      preview.onclick = () => openHtml(url, item.name, () => projectFileDetails(thread, path, item, directory));
      actions.prepend(preview);
    }
    body.append(back, node('p', 'workspace-file-path', path), actions);
    if (item.kind === 'image') {
      const preview = node('img', 'workspace-file-preview');
      preview.src = url + '&preview=1';
      preview.alt = item.name;
      preview.onerror = () => preview.replaceWith(node('p', 'field-hint', '图片预览暂不可用，可下载原图。'));
      body.append(preview);
    } else if (item.kind === 'text' && !isHtmlFile(item.name)) {
      const epoch = state.modalEpoch;
      const content = node('p', 'field-hint', '正在读取预览…');
      body.append(content);
      api(projectFileUrl(thread, path, '/api/file-text')).then(data => {
        if (state.modalEpoch !== epoch) return;
        content.replaceWith(node('pre', 'detail-text', data.text));
        if (data.truncated) body.append(node('p', 'field-hint', '这里只预览文件开头，可下载全文。'));
      }).catch(error => { if (state.modalEpoch === epoch) content.textContent = error.message; });
    }
  });
}

function eligibleMention(thread) {
  return thread && (referenceHost(thread) !== 'local' || thread.id !== state.threadId) &&
    !state.references.some(ref => referenceKey(ref) === referenceKey(thread));
}

function addReference(thread) {
  if (!eligibleMention(thread)) return;
  if (state.references.length >= 5) { toast('每条消息最多引用 5 个会话'); return; }
  const entry = {id: thread.id, title: titleOf(thread)};
  if (referenceHost(thread) !== 'local') {
    entry.hostId = thread.hostId;
    entry.hostLabel = thread.hostLabel || thread.hostId;
  }
  state.references.push(entry);
  saveDraft();
  drawImages();
  updateComposer();
}

function mentionMatches(query) {
  return state.threads.filter(thread => eligibleMention(thread) &&
    [thread.title, thread.cwd].some(value => String(value || '').toLocaleLowerCase().includes(query.toLocaleLowerCase())))
    .slice(0, 5);
}

function closeMention() {
  clearTimeout(workspace.mentionTimer);
  workspace.mention?.controller?.abort();
  workspace.mention = null;
  show('mention-popup', false);
}

function updateMention() {
  if (state.ime || !state.snapshot?.live || !state.workspaceReady || state.workspaceReadOnly) return;
  const input = $('message');
  const end = input.selectionEnd;
  if (end !== input.selectionStart) { closeMention(); return; }
  const match = input.value.slice(0, end).match(/(?:^|[\s（(，。])@([^\n@]{0,80})$/);
  if (!match) { closeMention(); return; }
  const start = end - match[1].length - 1;
  if (workspace.mention?.start === start && workspace.mention?.query === match[1]) return;
  closeMention();
  const items = mentionMatches(match[1]);
  const mention = {start, end, query: match[1], index: 0, items, thread: state.threadId, sender: state.workspaceHost,
    results: new Map([['local', items]]), cursors: new Map(), errors: new Map()};
  workspace.mention = mention;
  drawMention(mention);
  workspace.mentionTimer = setTimeout(() => searchMentions(mention), mention.query.trim() ? 250 : 0);
}

async function searchMentions(mention, more = false) {
  if (workspace.mention !== mention || mention.controller) return;
  const controller = new AbortController();
  mention.controller = controller;
  mention.loading = true;
  mention.errors.clear();
  const active = () => workspace.mention === mention && mention.thread === state.threadId &&
    mention.sender === state.workspaceHost && !controller.signal.aborted;
  const term = mention.query.trim();
  const options = {signal: controller.signal, timeoutMs: 36000, host: mention.sender};
  const update = () => {
    const chosen = mention.items[mention.index];
    mention.items = [...mention.results.values()].flat().filter(eligibleMention);
    const index = chosen ? mention.items.findIndex(item => referenceKey(item) === referenceKey(chosen)) : -1;
    mention.index = Math.max(0, index);
    drawMention(mention);
  };
  const searchHost = async (host, cursor) => {
    const params = new URLSearchParams({q: term});
    if (host !== 'local') {
      params.set('scope', 'mentions');
      params.set('hostId', host);
    }
    if (cursor) params.set('cursor', cursor);
    try {
      const data = await api('/api/thread-search?' + params, options);
      if (!active()) return;
      const found = (data.threads || []).filter(thread => referenceHost(thread) === host && eligibleMention(thread));
      if (found.length || !cursor) mention.results.set(host, found);
      if (data.nextCursor) mention.cursors.set(host, data.nextCursor);
      else mention.cursors.delete(host);
      update();
    } catch (error) {
      if (active()) mention.errors.set(host, host === 'local' ? error.message : '部分主机暂时无法搜索');
    }
  };
  const discover = async () => {
    try {
      const data = await api('/api/thread-search?scope=mentions', options);
      if (!active()) return;
      const words = term.toLocaleLowerCase().split(/\s+/).filter(Boolean);
      for (const {id} of data.hosts || []) {
        if (id === 'local') continue;
        const candidates = (data.threads || []).filter(thread => thread.hostId === id && eligibleMention(thread) &&
          words.every(word => [thread.title, thread.hostLabel, thread.id].some(value =>
            String(value || '').toLocaleLowerCase().includes(word))));
        mention.results.set(id, candidates.slice(0, 5));
      }
      update();
      if (term) await Promise.all([...mention.results.keys()].filter(host => host !== 'local').map(host => searchHost(host)));
    } catch (error) {
      // Older computer components only expose the existing local search.
      if (active() && error.status !== 404 && error.code !== 'bad_search')
        mention.errors.set('catalog', '其他主机的会话暂时无法读取');
    }
  };
  drawMention(mention);
  try {
    if (more) await Promise.all([...mention.cursors].map(([host, cursor]) => searchHost(host, cursor)));
    else {
      mention.cursors.clear();
      const tasks = [discover()];
      if (term) tasks.push(searchHost('local'));
      await Promise.all(tasks);
    }
  } finally {
    mention.controller = null;
    mention.loading = false;
    if (workspace.mention === mention) drawMention(mention);
  }
}

function drawMention(mention) {
  const panel = $('mention-popup');
  panel.replaceChildren(node('div', 'mention-caption', '引用会话'));
  mention.items.forEach((thread, index) => {
    const button = node('button', 'mention-choice' + (index === mention.index ? ' selected' : ''), titleOf(thread));
    if (referenceHost(thread) !== 'local') button.append(node('span', 'mention-host', thread.hostLabel || thread.hostId));
    button.type = 'button';
    button.onpointerdown = event => event.preventDefault();
    button.onclick = () => pickMention(mention, thread);
    panel.append(button);
  });
  const error = mention.errors.values().next().value;
  if (mention.loading || !mention.items.length || error) {
    panel.append(node('p', 'field-hint', error ||
      (mention.loading ? '正在搜索…' : mention.query.trim() ? '这页没有匹配的会话' : '输入标题搜索会话')));
  }
  if (mention.cursors.size || error) {
    const more = node('button', 'mention-choice', error ? '重试搜索' : '继续搜索更早会话');
    more.type = 'button';
    more.disabled = mention.loading;
    more.onpointerdown = event => event.preventDefault();
    more.onclick = () => searchMentions(mention, !error);
    panel.append(more);
  }
  show('mention-popup', true);
}

function pickMention(mention, thread) {
  if (workspace.mention !== mention || mention.thread !== state.threadId) return;
  const input = $('message');
  input.setRangeText('', mention.start, mention.end, 'end');
  closeMention();
  addReference(thread);
  resizeMessage();
  input.focus();
}

function mentionKey(event) {
  const mention = workspace.mention;
  if (!mention || state.ime || state.imeGuard || event.isComposing || event.keyCode === 229 || event.which === 229) return false;
  if (event.key === 'Escape') { closeMention(); event.preventDefault(); return true; }
  if (!mention.items.length) return false;
  if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
    const step = event.key === 'ArrowUp' ? -1 : 1;
    mention.index = (mention.index + step + mention.items.length) % mention.items.length;
    drawMention(mention);
  } else if (event.key === 'Enter' && !event.shiftKey) {
    pickMention(mention, mention.items[mention.index]);
  } else return false;
  event.preventDefault();
  return true;
}

function openMentionPicker() {
  const input = $('message');
  if (!state.snapshot?.live || !state.workspaceReady || state.workspaceReadOnly || input.selectionStart === undefined) return;
  const space = input.selectionStart && !/\s/.test(input.value[input.selectionStart - 1]) ? ' ' : '';
  input.setRangeText(space + '@', input.selectionStart, input.selectionEnd, 'end');
  input.focus();
  updateMention();
}

function openImageOptions() {
  openModal('添加图片', body => {
    const actions = node('div', 'workspace-menu');
    const choose = node('button', 'secondary-button', '从设备选择');
    choose.onclick = () => { closeModal(); $('image-input').click(); };
    const paste = node('button', 'secondary-button', '从剪贴板粘贴');
    paste.onclick = async () => {
      if (!navigator.clipboard?.read) { toast('可在输入框长按粘贴，或从设备选择图片'); return; }
      try {
        const clipboard = await navigator.clipboard.read();
        const files = [];
        for (const item of clipboard) {
          const type = item.types.find(value => ['image/png', 'image/jpeg', 'image/webp'].includes(value));
          if (type) files.push(new File([await item.getType(type)], '剪贴板.' + type.split('/')[1], {type}));
          if (files.length === 4) break;
        }
        if (!files.length) { toast('剪贴板没有 PNG、JPEG 或 WebP 图片'); return; }
        closeModal();
        uploadImages(files);
      } catch (error) {
        toast('无法读取剪贴板，可在输入框粘贴或从设备选择图片');
      }
    };
    actions.append(choose, paste);
    body.append(actions);
  });
}
