"""Remote presentation protocol: bounded pages, projected deltas and lazy detail.

Native state and tool outputs stay on the workstation. No raw native patch,
tool result, embedded screenshot or private metadata crosses this API.
"""
import base64
from collections import OrderedDict
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

from .native import FILE_HEADER, REFERENCE_HEADER, REQUEST_HEADER, UUID, NativeEngine, check_thread, valid_reference_host
from .delegation import delegation_tool, parse_delegation
from .security import ApiError
from .file_citations import (CARD, absolute_file_path, file_citations, public_media_path,
                             strip_citations, windows_markdown_links)
from .questions import ASYNC_INPUT, async_replies, pending_indicator, pending_input_item, pending_requests, question_form

MAX_WIRE = 65536
PAGE_BYTES = 38000
PAGE_ROWS = 24
DETAIL_CHARS = 6000
MESSAGE_CHARS = 12000
MESSAGE_BYTES = 24000


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def clip(value, size=400):
    return str(value or '')[:size]


def message_text(item):
    value = item.get('text') or ''
    if isinstance(value, dict):
        value = value.get('text') or ''
    return value if isinstance(value, str) else ''


def turn_items(turn):
    items = turn.get('items') or []
    if any(isinstance(item, dict) and item.get('type') == 'userMessage' for item in items):
        return items
    inputs = (turn.get('params') or {}).get('input')
    return [{'id': 'input', 'type': 'userMessage', 'content': inputs}, *items] if inputs else items


def user_message_contents(item):
    contents = item.get('content') or item.get('input') or []
    if isinstance(contents, str):
        return [{'type': 'text', 'text': contents}]
    return contents if isinstance(contents, list) else []


def delegated_prompt(item, kind):
    if kind == 'functionCallOutput' and delegation_tool(item):
        return parse_delegation(item.get('output'))
    if kind in ('userMessage', 'steeringUserMessage'):
        content = user_message_contents(item)
        if len(content) == 1 and isinstance(content[0], dict) and content[0].get('type') in ('text', 'input_text'):
            return parse_delegation(content[0].get('text'))
    return None


def work_duration(turn):
    def timestamp(value):
        return type(value) in (float, int) and 0 < value < 253402300800000

    started = turn.get('turnStartedAtMs')
    if not timestamp(started):
        started = turn.get('firstTurnWorkItemStartedAtMs')
    reply = turn.get('finalAssistantStartedAtMs')
    if timestamp(started) and timestamp(reply) and reply >= started:
        return round(reply - started)
    duration = turn.get('durationMs')
    if type(duration) in (float, int) and 0 <= duration < 253402300800000:
        return round(duration)
    completed = turn.get('turnCompletedAtMs')
    if timestamp(started) and timestamp(completed) and completed >= started:
        return round(completed - started)
    return None


def message_time(turn, item, kind):
    def valid(value):
        return type(value) in (int, float) and 0 < value < 253402300800000

    def by_id(key):
        table = turn.get(key)
        return table.get(item.get('id')) if isinstance(table, dict) else None

    assistant = kind in ('agentMessage', 'message')
    measured = ([item.get('completedAtMs'), by_id('agentMessageCompletedAtMsById')]
                if assistant else [item.get('sentAtMs'), item.get('createdAtMs')])
    measured.extend([item.get('timestampMs'), item.get('startedAtMs')])
    if kind == 'steeringUserMessage':
        # The containing turn may have started long before this follow-up.
        measured.append(item.get('completedAtMs'))
    for value in measured:
        if valid(value):
            return {'at': round(value), 'source': 'message'}
    started, completed = turn.get('turnStartedAtMs'), turn.get('turnCompletedAtMs')
    if assistant:
        if kind == 'agentMessage' and item.get('phase') not in (None, 'final_answer'):
            return None
        if turn.get('status') not in ('completed', 'failed', 'interrupted'):
            return None
        duration = turn.get('durationMs')
        if not valid(completed) and valid(started) and type(duration) in (int, float) and 0 <= duration < 31536000000:
            completed = started + duration
        return {'at': round(completed), 'source': 'turnEnd'} if valid(completed) else None
    if kind == 'userMessage' and valid(started):
        return {'at': round(started), 'source': 'turnStart'}
    return None


def visible_user_text(text):
    """Recognize the desktop's bounded reference envelope for display in a message bubble."""
    if not text.startswith((FILE_HEADER + '\n', REFERENCE_HEADER + '\n')):
        return text, []
    marker = '\n\n' + REQUEST_HEADER + '\n'
    position = text.find(marker, 0, 18000)
    if position < 0:
        return text, []
    attachments = []
    try:
        header = text[:position].splitlines()
        if header[0] == FILE_HEADER:
            files = json.loads(header[1])
            if isinstance(files, list):
                attachments.extend({'type': 'projectFile', 'name': file['name'][:255], 'path': file['path']}
                                   for file in files[:8] if isinstance(file, dict)
                                   and isinstance(file.get('name'), str) and absolute_file_path(file.get('path'), 1800))
            header = header[2:]
        if header and header[0] == REFERENCE_HEADER:
            chats = json.loads(header[2])
            if isinstance(chats, list):
                for chat in chats[:5]:
                    if (not isinstance(chat, dict) or not valid_reference_host(chat.get('hostId'))
                            or not UUID.fullmatch(str(chat.get('threadId', '')))):
                        continue
                    ref = {'type': 'chatReference', 'threadId': chat['threadId']}
                    if chat['hostId'] != 'local':
                        ref['hostId'] = chat['hostId']
                    attachments.append(ref)
    except (IndexError, ValueError, TypeError):
        return text, []
    return (text[position + len(marker):], attachments) if attachments else (text, [])


def message_chunk(text, offset=0, budget=MESSAGE_BYTES):
    """A contiguous, bounded reply slice; never split a native file citation.

    Keep whitespace verbatim so joining slices also preserves code, words and
    Markdown. Only a small window is examined, even for a huge native string.
    """
    end = min(len(text), offset + MESSAGE_CHARS)
    if len(encoded(text[offset:end])) > budget:
        low, high = offset + 1, end
        while low < high:
            middle = (low + high + 1) // 2
            if len(encoded(text[offset:middle])) <= budget:
                low = middle
            else:
                high = middle - 1
        end = low
    # CARD is at most 4118 characters. A citation crossing the boundary belongs
    # wholly to one slice, so its source syntax never flashes in the message.
    for match in CARD.finditer(text, max(offset, end - 4120), min(len(text), end + 4120)):
        if match.start() < end < match.end():
            end = match.start() if match.start() > offset else match.end()
            break
    return strip_citations(text[offset:end], trim=False), end


def bounded(value, budget=1600, depth=0):
    """Copy a small preview with a *shared* character budget, never serializing raw values."""
    left = [budget]
    truncated = [False]
    def walk(obj, level):
        if left[0] <= 0 or level > 7:
            truncated[0] = True
            return '…'
        if isinstance(obj, str):
            count = min(left[0], 2000)
            text = obj[:count]
            left[0] -= len(text)
            if len(obj) > len(text):
                truncated[0] = True
                text += '…'
            return text
        if obj is None or isinstance(obj, (int, float, bool)):
            left[0] -= 20
            return obj
        if isinstance(obj, (list, tuple)):
            result = []
            for item in obj:
                if left[0] <= 0 or len(result) >= 32:
                    truncated[0] = True
                    break
                left[0] -= 8
                result.append(walk(item, level + 1))
            return result
        if isinstance(obj, dict):
            result = {}
            for key, item in obj.items():
                if key == '_meta':
                    continue
                if left[0] <= 0 or len(result) >= 32:
                    truncated[0] = True
                    break
                name = clip(key, 100)
                left[0] -= len(name) + 8
                result[name] = walk(item, level + 1)
            return result
        truncated[0] = True
        return '[不支持的内容]'
    result = walk(value, depth)
    return result, truncated[0]


def detail_parts(value, depth=0):
    """Yield existing strings by reference. Callers slice, so 900MB text is not copied."""
    if depth > 30:
        yield '[嵌套内容过深]\n'
    elif isinstance(value, str):
        if value.startswith('data:') and len(value) > 4096:
            yield '[内嵌媒体，未载入文本；图片通过附件单独打开]\n'
        else:
            yield value
            yield '\n'
    elif isinstance(value, dict):
        if value.get('type') in ('image', 'image_url') and ('data' in value or 'image_url' in value):
            yield '[图片附件]\n'
            return
        for name, item in value.items():
            if name in ('_meta', 'base64', 'data'):
                continue
            yield clip(name, 100) + ':\n'
            yield from detail_parts(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from detail_parts(item, depth + 1)
    elif value is not None:
        yield clip(value, 100) + '\n'


def text_chunk(value, offset, size=DETAIL_CHARS):
    parts = []
    collected = 0
    skipped = 0
    more = False
    for part in detail_parts(value):
        if skipped + len(part) <= offset:
            skipped += len(part)
            continue
        start = max(0, offset - skipped)
        take = min(size - collected, len(part) - start)
        if take:
            parts.append(part[start:start + take])
            collected += take
        if start + take < len(part) or collected == size:
            more = True
            break
        skipped += len(part)
    # An exact boundary can yield one final empty page; it keeps memory bounded
    # without scanning the entire remaining output just to count it.
    return ''.join(parts), more


def approval_parts(value, depth=0):
    """Lossless JSON stream for approvals. No metadata/media field is omitted."""
    if depth > 100:
        raise ApiError('desktop_required', '审批内容嵌套过深，请在电脑端查看', 409)
    if isinstance(value, str):
        yield '"'
        for offset in range(0, len(value), 1024):
            yield json.dumps(value[offset:offset + 1024], ensure_ascii=False)[1:-1]
        yield '"'
    elif isinstance(value, dict):
        yield '{'
        for index, (key, child) in enumerate(value.items()):
            if not isinstance(key, str):
                raise ApiError('desktop_required', '审批内容格式无法完整呈现，请在电脑端查看', 409)
            if index:
                yield ',\n'
            yield from approval_parts(key, depth + 1)
            yield ': '
            yield from approval_parts(child, depth + 1)
        yield '}'
    elif isinstance(value, (list, tuple)):
        yield '['
        for index, child in enumerate(value):
            if index:
                yield ',\n'
            yield from approval_parts(child, depth + 1)
        yield ']'
    elif value is None or isinstance(value, (bool, int, float)):
        yield json.dumps(value, allow_nan=False)
    else:
        raise ApiError('desktop_required', '审批内容格式无法完整呈现，请在电脑端查看', 409)


def approval_chunk(value, offset):
    parts, length, skipped = [], 0, 0
    for part in approval_parts(value):
        if skipped + len(part) <= offset:
            skipped += len(part)
            continue
        start = max(0, offset - skipped)
        take = min(DETAIL_CHARS - length, len(part) - start)
        parts.append(part[start:start + take])
        length += take
        if length == DETAIL_CHARS:
            return ''.join(parts), True
        skipped += len(part)
    return ''.join(parts), False


class RemoteViews:
    def __init__(self, engine, instance):
        self.engine = engine
        self.instance = instance
        self.secret = secrets.token_bytes(32)
        self.cache = OrderedDict()
        self.lock = threading.RLock()

    def message_version(self, thread, row, text):
        digest = hashlib.sha256(encoded([getattr(self.engine, 'generation', 0),
            getattr(self.engine, 'owners', {}).get(thread)]))
        if len(text) <= 262144:
            # Ordinary replies get an exact content revision, independent of
            # unrelated tool/status updates in the same native conversation.
            digest.update(text.encode())
        else:
            # Native updates are copy-on-write. For exceptional huge replies,
            # fence the immutable source/revision without hashing 900MB.
            digest.update(encoded([id(row['value']), id(text), len(text),
                getattr(self.engine, 'revisions', {}).get(thread)]))
            digest.update(text[:6000].encode())
            digest.update(text[-6000:].encode())
        return hmac.new(self.secret, digest.digest(), hashlib.sha256).hexdigest()[:32]

    def token(self, thread, kind, **data):
        payload = encoded(dict(data, t=thread, k=kind, i=self.instance, e=int(time.time() // 3600) * 3600 + 7200))
        body = base64.urlsafe_b64encode(payload).decode().rstrip('=')
        tag = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()[:32]
        return body + '.' + tag

    def untoken(self, value, thread, kind):
        try:
            if not isinstance(value, str) or len(value) > 4096:
                raise ValueError()
            body, tag = value.rsplit('.', 1)
            expected = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()[:32]
            if not hmac.compare_digest(tag, expected):
                raise ValueError()
            data = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
            if data['t'] != thread or data['k'] != kind or data['i'] != self.instance or data['e'] < time.time():
                raise ValueError()
            return data
        except (ValueError, KeyError, TypeError):
            raise ApiError('cursor_expired', '阅读位置已失效，请刷新后重试', 409)

    def source(self, thread):
        check_thread(thread)
        if hasattr(self.engine, 'remote_state'):
            return self.engine.remote_state(thread)
        snapshot = self.engine.snapshot(thread)
        return {'state': snapshot, 'live': snapshot.get('live', False), 'loading': False}

    def rows(self, state):
        result = []
        turns = NativeEngine._turns(state)
        for number, turn in enumerate(turns):
            identity = clip(turn.get('turnId') or turn.get('id') or 'pending-' + str(number), 100)
            group = None
            work = last_work = None
            finished = turn.get('status') in ('completed', 'complete', 'interrupted', 'failed', 'cancelled', 'canceled')
            for index, item in enumerate(turn_items(turn)):
                if not isinstance(item, dict):
                    continue
                key = identity + '/' + clip(item.get('id') or 'item-' + str(index), 120)
                kind = item.get('type') or item.get('kind')
                # imageView is a tool viewing a file. Sent images stay in message content.
                is_work = kind == 'imageView'
                replies = async_replies(item)
                delegation = delegated_prompt(item, kind)
                if replies:
                    group = None
                    row = {'key': key, 'turn': identity, 'kind': 'asyncQuestionHistory', 'value': replies,
                           'time': message_time(turn, item, kind)}
                elif delegation:
                    group = None
                    row = {'key': key, 'turn': identity, 'kind': 'delegatedMessage', 'value': item,
                           'delegation': delegation, 'time': message_time(turn, item,
                               'steeringUserMessage' if kind == 'steeringUserMessage' else 'userMessage')}
                elif kind in ('userMessage', 'steeringUserMessage', 'agentMessage', 'message', 'imageView', 'userInputResponse'):
                    group = None
                    row = {'key': key, 'turn': identity, 'kind': kind, 'value': item}
                    if kind in ('userMessage', 'steeringUserMessage', 'agentMessage', 'message'):
                        row['time'] = message_time(turn, item, kind)
                    if kind in ('agentMessage', 'message') and item.get('phase') == 'commentary':
                        row['files'] = file_citations(message_text(item))
                        is_work = not row['files']
                else:
                    if group is not None:
                        group['value'].append((key, item))
                        continue
                    group = row = {'key': key + '/activity', 'turn': identity,
                                   'kind': 'activityGroup', 'value': [(key, item)]}
                    is_work = True
                if is_work:
                    if work is None:
                        work = last_work = {'id': row['key'], 'finished': finished}
                    row['work'] = work
                else:
                    work = None
                result.append(row)
            if last_work and finished:
                duration = work_duration(turn)
                if duration is not None:
                    last_work['durationMs'] = duration
            if turn.get('error'):
                result.append({'key': identity + '/error', 'turn': identity, 'kind': 'error', 'value': turn['error']})
            if turn.get('status') == 'interrupted':
                result.append({'key': identity + '/stopped', 'turn': identity, 'kind': 'error', 'value': '这一轮已停止。'})
        return result, turns

    def title(self, item):
        kind = item.get('type') or item.get('kind')
        if kind == 'commandExecution':
            return clip(item.get('command') or '执行命令', 180).split('\n')[0]
        if kind == 'mcpToolCall':
            return clip((item.get('server') or '') + ' · ' + (item.get('tool') or '调用工具'), 180)
        return {'reasoning': '思考过程', 'fileChange': '文件修改', 'webSearch': '搜索网页',
                'contextCompaction': '整理上下文', 'plan': '工作计划'}.get(kind, clip(item.get('name') or kind or '执行过程', 180))

    def project(self, thread, row, message_budget=MESSAGE_BYTES):
        item, kind = row['value'], row['kind']
        projected = {'id': row['key'], 'type': kind}
        if row.get('time'):
            projected['time'] = row['time']
        if kind == 'activityGroup':
            counts = {}
            for _, child in item:
                category = clip(child.get('type') or 'tool', 40)
                if category not in counts and len(counts) >= 12:
                    category = 'other'
                counts[category] = counts.get(category, 0) + 1
            projected.update(count=len(item), counts=counts, title=self.title(item[-1][1]),
                status=item[-1][1].get('status'), detail=self.token(thread, 'tools', row=row['key'], offset=0))
        elif kind == 'delegatedMessage':
            delegation = row['delegation']
            first, offset = delegation.chunk(0, message_budget)
            source = delegation.source_thread
            info = {'partial': delegation.partial}
            if source and source != thread and UUID.fullmatch(source):
                info['sourceThreadId'] = source
            projected.update(type='userMessage', content=[{'type': 'text', 'text': first}], delegation=info)
            if offset < delegation.length:
                version = self.message_version(thread, row, delegation.raw)
                projected['body'] = {'version': version, 'offset': offset,
                    'next': self.token(thread, 'message', row=row['key'], version=version, offset=offset)}
                # Older packaged pages can still read the prompt as a user message.
                projected['detail'] = self.token(thread, 'detail', row=row['key'], version=version, offset=0)
        elif kind in ('userMessage', 'steeringUserMessage'):
            output, remaining, truncated = [], 1200, False
            references = []
            for content in user_message_contents(item):
                if len(output) >= 12:
                    truncated = True
                    break
                if not isinstance(content, dict):
                    continue
                subtype = content.get('type')
                if subtype in ('text', 'input_text'):
                    text = content.get('text') or ''
                    if isinstance(text, dict):
                        text = text.get('text') or ''
                    text, found = visible_user_text(text) if isinstance(text, str) else ('', [])
                    references.extend(found[:max(0, 13 - len(references))])
                    output.append({'type': 'text', 'text': text[:remaining]})
                    truncated = truncated or len(text) > remaining
                    remaining = max(0, remaining - len(text))
                elif subtype in ('localImage', 'image') and len(output) < 8:
                    path = content.get('path') or content.get('url') or content.get('image_url')
                    if isinstance(path, str) and not path.startswith('data:') and len(path) <= remaining:
                        remaining -= len(path)
                        # Bundled mobile pages resolve file URLs before asking the gateway for media.
                        if subtype == 'localImage' and os.name == 'nt':
                            path = public_media_path(path)
                        output.append({'type': subtype, 'path' if subtype == 'localImage' else 'url': path})
                    else:
                        truncated = True
                        output.append({'type': 'text', 'text': '[内嵌图片，原图保留在电脑端] '})
            projected.update(type='userMessage', content=output[:12])
            if references:
                attachments = []
                for ref in references:
                    if ref['type'] == 'chatReference':
                        if 'hostId' in ref:
                            label = getattr(self.engine, 'reference_label', None)
                            title, host = label(ref['hostId'], ref['threadId']) if label else (None, ref['hostId'])
                            ref = dict(ref, title=clip(title or '引用的会话', 120), hostLabel=clip(host, 120))
                        else:
                            metadata = getattr(self.engine, 'catalog', {}).get(ref['threadId'], {})
                            ref = dict(ref, title=clip(metadata.get('title') or '引用的会话', 120))
                    if len(encoded([*attachments, ref])) > 3400:
                        break
                    attachments.append(ref)
                projected['references'] = attachments
            if truncated:
                projected['detail'] = self.token(thread, 'detail', row=row['key'], offset=0)
        elif kind in ('agentMessage', 'message'):
            text = message_text(item)
            first, offset = message_chunk(text, budget=message_budget)
            if os.name == 'nt' and offset == len(text):
                compatible = windows_markdown_links(first)
                if len(encoded(compatible)) <= message_budget:
                    first = compatible
            projected.update(type='agentMessage', text=first, phase=clip(item.get('phase'), 30))
            files = row['files'] if 'files' in row else file_citations(text)
            if files:
                projected['files'] = ([dict(file, path=public_media_path(file['path'])) for file in files]
                                      if os.name == 'nt' else files)
            if offset < len(text):
                version = self.message_version(thread, row, text)
                projected['body'] = {'version': version, 'offset': offset,
                    'next': self.token(thread, 'message', row=row['key'], version=version, offset=offset)}
                projected['textLength'] = len(text)
                # Compatibility for a web page already open during an update.
                projected['detail'] = self.token(thread, 'detail', row=row['key'], offset=0)
        elif kind == 'asyncQuestionHistory':
            projected.update(type='questionHistory', questions=[clip(q['question'], 420) for q in item[:3]],
                             completed=True)
        elif kind == 'userInputResponse':
            # This historical item can contain secret answers. Only show the questions.
            prompts = [clip(q.get('question'), 420) for q in (item.get('questions') or [])[:3] if isinstance(q, dict)]
            projected.update(type='questionHistory', questions=prompts, completed=item.get('completed') is True)
        elif kind == 'imageView':
            projected.update(path=clip(item.get('path') or item.get('filePath'), 2048))
        else:
            projected.update(text=clip(item if isinstance(item, str) else item.get('message'), 1200))
        result = {'id': row['key'], 'items': [projected], 'status': 'completed'}
        if row.get('work'):
            result['work'] = row['work']
        return result

    def requests(self, thread, state, turns, token=None):
        result = []
        source = getattr(self.engine, 'answer_requests', None)
        requests = source(thread, state, turns) if source else pending_requests(thread, state)
        for request in requests:
            identity = request.get('token') or self.engine._request_token(thread, request, state)
            if token is not None and identity != token:
                continue
            if 'token' in request:
                record = dict(request)
            else:
                params = request.get('params') or {}
                changes = params.get('changes')
                if changes is None and request.get('method') == 'item/fileChange/requestApproval':
                    for turn in turns:
                        if (turn.get('turnId') or turn.get('id')) == params.get('turnId'):
                            changes = next((item.get('changes') for item in turn.get('items', []) if item.get('id') == params.get('itemId')), None)
                record = {'token': identity, 'method': request.get('method'),
                    **{key: params.get(key) for key in ('command', 'cwd', 'reason', 'questions', 'availableDecisions')},
                    'changes': changes,
                    'extra': {key: params[key] for key in ('networkApprovalContext', 'additionalPermissions', 'grantRoot') if params.get(key) is not None},
                    'canAccept': bool(params.get('command') or changes or params.get('networkApprovalContext') or params.get('additionalPermissions') or params.get('grantRoot'))}
            form = question_form(request)
            if form is not None:
                record = {'token': identity, 'method': request.get('method'), 'questionForm': form}
            result.append(record)
            if token is not None or len(result) >= 8:
                break
        return result

    def header(self, thread, source, turns):
        state = source['state']
        metadata = getattr(self.engine, 'catalog', {}).get(thread, {})
        runtime = state.get('threadRuntimeStatus') or state.get('runtime') or metadata.get('status') or {'type': 'notLoaded'}
        if not isinstance(runtime, dict):
            runtime = {'type': clip(runtime)}
        live = source['live']
        active = None
        if live and turns and runtime.get('type') == 'active' and turns[-1].get('status') == 'inProgress':
            active = turns[-1].get('turnId') or turns[-1].get('id')
        requests = []
        waiting = pending_indicator(thread, state) if live else None
        if not live and isinstance(runtime, dict):
            # The native catalog can know a background chat is waiting before it has an owner snapshot.
            flags = runtime.get('activeFlags') or []
            if 'waitingOnUserInput' in flags:
                waiting = 'question'
            elif 'waitingOnApproval' in flags:
                waiting = 'approval'
        if live:
            for record in self.requests(thread, state, turns):
                if 'questionForm' in record:
                    form = record['questionForm']
                    preview = {'token': record['token'], 'method': record['method'], 'type': 'question'}
                    if len(encoded(form)) <= 2300:
                        preview['questionForm'] = form
                    else:
                        preview['questionCursor'] = self.token(thread, 'question', request=record['token'], offset=0)
                        preview['canAnswer'] = form['canAnswer']
                        preview['canSkip'] = form.get('canSkip', False)
                    requests.append(preview)
                    continue
                preview, truncated = bounded(record, 1300)
                if truncated:
                    preview = {'token': record['token'], 'method': record['method'],
                        'reason': clip(record.get('reason'), 300), 'canAccept': False, 'reviewRequired': True,
                        'detail': self.token(thread, 'request', request=record['token'], offset=0)}
                requests.append(preview)
            if not any(request.get('type') == 'question' and request.get('method') != ASYNC_INPUT
                       for request in requests):
                # A pending item can arrive before its answerable request record.
                pending = pending_input_item(turns)
                if pending:
                    prompts = [{'id': str(index), 'question': clip(value.get('question'), 550),
                                'header': clip(value.get('header'), 160), 'options': []}
                               for index, value in enumerate((pending.get('questions') or [])[:3])
                               if isinstance(value, dict) and value.get('question')]
                    if prompts:
                        requests.append({'token': 'waiting-input-item', 'type': 'question',
                                         'questionForm': {'questions': prompts, 'canAnswer': False, 'message': ''}})
                    waiting = 'question'
        title = (self.engine.thread_title(thread, state) if hasattr(self.engine, 'thread_title')
                 else state.get('title') or metadata.get('title'))
        return {'id': thread, 'title': clip(title or 'Codex 会话', 300),
            'cwd': clip(state.get('cwd') or metadata.get('cwd'), 1200), 'runtime': {'type': clip(runtime.get('type'), 60)},
            'model': clip(state.get('latestModel') or state.get('model'), 120) or None,
            'effort': clip(state.get('latestReasoningEffort') or state.get('effort'), 40) or None,
            'live': live, 'activeTurnId': active, 'transitioning': live and runtime.get('type') == 'active' and not active,
            'requests': requests, 'requestCount': sum(1 for _ in pending_requests(thread, state)) +
                        sum(record.get('method') == ASYNC_INPUT for record in requests),
            'waiting': waiting,
            'needsActivation': not live, 'loading': source.get('loading', False),
            'historyLoading': source.get('historyLoading', False),
            'syncMessage': clip(source.get('message'), 200)}

    @staticmethod
    def incomplete(state):
        history = state.get('turnHistory') or {}
        return (history.get('kind') == 'canonical' and not history.get('history', {}).get('isComplete', True)
                or state.get('turnsPagination', {}).get('hasLoadedOldest') is False
                or any(turn.get('itemsPagination', {}).get('hasLoadedOldest') is False for turn in NativeEngine._turns(state)))

    def page(self, thread, since=None, cursor=None):
        source = self.source(thread)
        rows, turns = self.rows(source['state'])
        end = len(rows)
        if cursor:
            position = self.untoken(cursor, thread, 'history')
            end = next((index for index, row in enumerate(rows) if row['key'] == position['anchor']), -1)
            if end < 0:
                raise ApiError('history_changed', '历史位置已变化，请回到最新后继续阅读', 409)
            if end == 0 and (source.get('nextCursor') or self.incomplete(source['state'])) and hasattr(self.engine, 'remote_older'):
                self.engine.remote_older(thread)
                source = self.source(thread)
                rows, turns = self.rows(source['state'])
                end = next((index for index, row in enumerate(rows) if row['key'] == position['anchor']), 0)
        header = self.header(thread, source, turns)
        page_budget = min(PAGE_BYTES, MAX_WIRE - len(encoded(header)) - 8000)
        page = []
        used = 0
        start = end
        for row in reversed(rows[:end]):
            projected = self.project(thread, row, max(512, min(MESSAGE_BYTES, page_budget - 12000)))
            size = len(encoded(projected))
            if page and (used + size > page_budget or len(page) >= PAGE_ROWS):
                break
            used += size
            page.append(projected)
            start -= 1
        page.reverse()
        more = start > 0 or bool(source.get('nextCursor')) or self.incomplete(source['state'])
        anchor = rows[start]['key'] if start < len(rows) else (rows[0]['key'] if rows else '')
        next_cursor = self.token(thread, 'history', anchor=anchor) if more and anchor else None
        header.update(earlierHistory=bool(next_cursor), historyCursor=next_cursor)
        epoch = hashlib.sha256(encoded([getattr(self.engine, 'generation', 0),
            getattr(self.engine, 'owners', {}).get(thread)])).hexdigest()[:16]
        view = {'instance': self.instance, 'threadId': thread, 'epoch': epoch, 'header': header, 'turns': page}
        # Tokens contain expiry times. Revision hashes exclude detail token entropy
        # by using a stable one-hour expiry bucket (token() is deterministic there).
        revision = hashlib.sha256(encoded(view)).hexdigest()[:32]
        view['revision'] = revision
        with self.lock:
            previous = self.cache.get((thread, since)) if since and not cursor else None
            if previous and previous['epoch'] != epoch:
                previous = None
            self.cache[(thread, revision)] = view
            self.cache.move_to_end((thread, revision))
            while len(self.cache) > 48:
                self.cache.popitem(last=False)
        if previous:
            before = {turn['id']: turn for turn in previous['turns']}
            changes = [turn for turn in page if before.get(turn['id']) != turn]
            response = {'mode': 'delta', 'instance': self.instance, 'threadId': thread,
                'epoch': epoch,
                'baseRevision': since, 'revision': revision, 'header': header,
                'order': [turn['id'] for turn in page], 'upserts': changes}
        else:
            response = dict(view, mode='reset' if not cursor else 'history')
        if len(encoded(response)) > MAX_WIRE:
            raise ApiError('view_budget', '此页内容暂时无法显示，请刷新后重试', 503)
        return response

    def detail(self, thread, token):
        # The signed purpose is inspected only to choose the verifier; it grants
        # no access until the full MAC, thread, instance and expiry are checked.
        try:
            unsigned = json.loads(base64.urlsafe_b64decode(token.split('.')[0] + '=' * (-len(token.split('.')[0]) % 4)))
            kind = unsigned['k']
        except Exception:
            raise ApiError('bad_detail', '详情位置无效')
        if kind not in ('detail', 'tools', 'request', 'message', 'question'):
            raise ApiError('bad_detail', '详情类型无效')
        position = self.untoken(token, thread, kind)
        source = self.source(thread)
        rows, turns = self.rows(source['state'])
        if kind in ('request', 'question'):
            record = next(iter(self.requests(thread, source['state'], turns, token=position['request'])), None)
            if record is None or not source['live']:
                raise ApiError('request_changed', '请求已在另一端处理或发生变化，请刷新', 409)
            if kind == 'question':
                form = record.get('questionForm')
                if not form:
                    raise ApiError('bad_detail', '问题类型已变化', 409)
                offset = position['offset']
                options = form['questions']
                return {'question': options[offset], 'canAnswer': form['canAnswer'], 'canSkip': form.get('canSkip', False),
                        'message': form['message'],
                        'next': (self.token(thread, kind, request=position['request'], offset=offset + 1)
                                 if offset + 1 < len(options) else None)}
            if 'questionForm' in record:
                raise ApiError('bad_detail', '此请求是问题，请从会话中打开', 409)
            value = record
        else:
            row = next((row for row in rows if row['key'] == position['row']), None)
            if row is None:
                raise ApiError('detail_changed', '内容位置已变化，请重新打开', 409)
            delegation = row.get('delegation')
            if kind == 'message' or (kind == 'detail' and delegation):
                if not delegation and row['kind'] not in ('agentMessage', 'message'):
                    raise ApiError('bad_detail', '详情类型不匹配')
                text = delegation.raw if delegation else message_text(row['value'])
                length = delegation.length if delegation else len(text)
                version = self.message_version(thread, row, text)
                offset = position.get('offset')
                if (position.get('version') != version or not isinstance(offset, int)
                        or offset < 0 or offset > length):
                    raise ApiError('message_changed', '回复已更新，请重新同步', 409)
                content, end = delegation.chunk(offset, MESSAGE_BYTES) if delegation else message_chunk(text, offset)
                result = {'text': content, 'offset': end, 'version': version,
                    'next': self.token(thread, kind, row=row['key'], version=version, offset=end)
                    if end < length else None}
                if delegation and delegation.partial:
                    result['partial'] = True
                return result
            if kind == 'tools':
                if row['kind'] != 'activityGroup':
                    raise ApiError('bad_detail', '详情类型不匹配')
                offset = position['offset']
                children = row['value'][offset:offset + 16]
                entries = [{'id': key, 'title': self.title(item), 'status': clip(item.get('status'), 40),
                            'detail': self.token(thread, 'detail', row=row['key'], item=key, offset=0)} for key, item in children]
                more = offset + len(children) < len(row['value'])
                return {'entries': entries, 'total': len(row['value']),
                    'next': self.token(thread, 'tools', row=row['key'], offset=offset + len(children)) if more else None}
            value = row['value']
            if 'item' in position:
                value = next((item for key, item in row['value'] if key == position['item']), None)
                if value is None:
                    raise ApiError('detail_changed', '执行记录已变化，请重新打开', 409)
            elif row['kind'] in ('agentMessage', 'message'):
                value = value.get('text') or ''
            elif row['kind'] in ('userMessage', 'steeringUserMessage'):
                value = value.get('content') or value.get('input') or []
        text, more = (approval_chunk(value, position['offset']) if kind == 'request'
                      else text_chunk(value, position['offset']))
        next_data = {key: value for key, value in position.items() if key not in ('t', 'k', 'i', 'e', 'offset')}
        result = {'text': text, 'next': self.token(thread, kind, **next_data,
                  offset=position['offset'] + len(text)) if more else None}
        if not source['live'] and kind != 'request':
            result['partial'] = True
        if kind == 'request' and not more:
            result['reviewToken'] = self.token(thread, 'reviewed', request=position['request'])
            result['canAccept'] = bool(record.get('canAccept'))
        return result

    def check_approval(self, thread, body):
        if body.get('decision') != 'accept':
            return
        token = body.get('requestToken')
        if not isinstance(token, str):
            raise ApiError('request_changed', '此请求已变化，请刷新', 409)
        source = self.source(thread)
        turns = NativeEngine._turns(source['state'])
        record = next(iter(self.requests(thread, source['state'], turns, token=token)), None)
        if record and 'questionForm' not in record and (record.get('reviewRequired') or bounded(record, 1300)[1]):
            receipt = self.untoken(body.get('reviewToken'), thread, 'reviewed')
            if receipt['request'] != token:
                raise ApiError('review_required', '请完整查看当前操作后再批准', 409)
