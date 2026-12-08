#!/usr/bin/env python3
"""Synthetic local QA only. This file is never bundled in the APK backend."""
import copy
import argparse
from http import HTTPStatus
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'server'))
from codex_link.http_server import Handler, WebServer
from codex_link.native import NativeEngine, message_with_references
from codex_link.security import ApiError, SecureState

THREAD = '11111111-1111-4111-8111-111111111111'
COLD = '22222222-2222-4222-8222-222222222222'
TURN = '33333333-3333-4333-8333-333333333333'


class FixtureEngine:
    def __init__(self, root):
        self.root = Path(root)
        self.on_change = lambda *args: None
        self.calls = 0
        self.prepare_calls = 0
        self.fail = None
        self.generation = 1
        self.bandwidth = 0
        self.read_failures = 0
        self.week_remaining = 52
        self.data = {'id': THREAD, 'title': '随时接续，电脑上的工作', 'cwd': str(self.root),
            'runtime': {'type': 'idle'}, 'model': 'gpt-6.1-sol', 'effort': 'high', 'revision': 1,
            'live': True, 'activeTurnId': None, 'transitioning': False, 'requests': [],
            'turns': [{'id': TURN, 'status': 'completed', 'items': [
                {'type': 'userMessage', 'content': [{'type': 'text', 'text': '帮我检查部署脚本，并整理下一步。'}]},
                {'type': 'reasoning', 'summary': ['先检查配置，再核对运行中的服务。'], 'content': []},
                {'type': 'commandExecution', 'command': 'python3 tools/check.py', 'status': 'completed', 'aggregatedOutput': '服务状态正常\n配置检查通过 · 8/8'},
                {'type': 'agentMessage', 'text': '配置检查通过，当前服务正常。\n\n### 接下来\n- 补充边界条件验证\n- 核对手机端的审批和断线恢复\n\n```python\nstatus = check_service()\nassert status.ready\n```\n所有工作仍在你的电脑上进行。'}]}]}
        self.cold = copy.deepcopy(self.data)
        self.cold.update(id=COLD, title='昨天的工作计划', live=False, needsActivation=True)
        self.extra_threads = {}
        self.extra_projects = []
        self.last_action = None

    def host_info(self):
        return {'id': 'synthetic-local-qa', 'label': '测试电脑 · 界面预览', 'platform': 'linux'}

    def status(self):
        return {'connected': True, 'versionSupported': True, 'host': self.host_info()}

    def threads(self, cursor=None):
        return {'threads': [{'id': value['id'], 'title': value['title'], 'cwd': value['cwd'],
                 'status': value['runtime'], 'projectId': value.get('projectId', 'fixture-project'),
                 'updatedAt': value.get('updatedAt', 1794600000)}
                for value in [*reversed(self.extra_threads.values()), self.data, self.cold]], 'nextCursor': None}

    def projects(self):
        return {'projects': [{'projectId': 'fixture-project', 'label': '论文写作', 'path': str(self.root)}, *self.extra_projects],
                'models': [{'id': 'gpt-6.1-sol', 'name': 'GPT-6.1 Sol'}, {'id': 'gpt-6-astra', 'name': 'GPT-6 Astra'}]}

    def snapshot(self, identity):
        current = self.data if identity == self.data['id'] else self.cold if identity == COLD else self.extra_threads.get(identity)
        if current is None:
            raise ApiError('not_found', '会话不存在', 404)
        return copy.deepcopy(current)

    def search_threads(self, query, cursor=None, offset=0):
        return [chat for chat in self.threads()['threads'] if query.casefold() in chat['title'].casefold()], None

    def usage(self, refresh=False):
        return {'asOf': int(time.time()), 'windows': [
            {'name': 'Codex', 'usedPercent': 36, 'remainingPercent': 64, 'windowMinutes': 300, 'resetsAt': int(time.time()) + 7200},
            {'name': 'Codex', 'usedPercent': 100 - self.week_remaining, 'remainingPercent': self.week_remaining,
             'windowMinutes': 10080, 'resetsAt': int(time.time()) + 86400}
        ]}

    def project_root(self, identity):
        return Path(self.snapshot(identity)['cwd']).resolve(strict=True)

    def file_roots(self, snapshot):
        return [self.root]

    def prepare_action(self, body, identity, uploads):
        self.prepare_calls += 1
        if body.get('text') == 'reject':
            raise ApiError('validation_failed', '模拟校验拒绝', 409)
        files = NativeEngine.prepare_uploaded_files(self, body, uploads, 0) if body.get('uploadedFiles') else []
        prepared = {'body': copy.deepcopy(body), 'identity': identity, 'files': files}
        if body.get('kind') == 'new':
            project = next((item for item in self.projects()['projects'] if item['projectId'] == body.get('projectId')), None)
            if not project:
                raise ApiError('bad_project', '请选择电脑端已登记的项目')
            prepared['project'] = project
        return prepared

    def execute_action(self, prepared):
        self.calls += 1
        if self.fail:
            raise ApiError(self.fail, '模拟操作结果', 409)
        body = prepared['body']
        kind = body['kind']
        self.last_action = {key: body[key] for key in ('kind', 'threadId', 'projectId', 'attachments', 'references',
                                                      'projectFiles', 'uploadedFiles') if key in body}
        target = body.get('threadId')
        current = self.cold if target == COLD else self.extra_threads.get(target, self.data)
        if kind == 'new':
            child = str(uuid.uuid4())
            project = prepared['project']
            self.extra_threads[child] = {
                'id': child, 'title': body['text'][:40], 'cwd': project['path'], 'projectId': project['projectId'],
                'runtime': {'type': 'idle'}, 'live': True, 'requests': [], 'updatedAt': int(time.time()),
                'revision': 1, 'turns': [{'id': str(uuid.uuid4()), 'status': 'completed', 'items': [
                    {'type': 'userMessage', 'content': [{'type': 'text', 'text': body['text']}]}]}]}
            self.on_change('catalog')
            return {'ok': True, 'threadId': child}
        if kind == 'rename':
            current.update(title=body['title'])
            self.on_change('thread', target)
            self.on_change('catalog')
            return {'ok': True, 'threadId': target, 'title': body['title']}
        if kind == 'fork':
            child = str(uuid.uuid4())
            self.extra_threads[child] = dict(copy.deepcopy(current), id=child, title=current['title'] + ' · 分叉',
                                             live=True, requests=[], runtime={'type': 'idle'}, updatedAt=int(time.time()))
            self.on_change('catalog')
            return {'ok': True, 'threadId': child}
        if kind == 'send':
            message = message_with_references(body.get('text', ''), [], prepared['files'])
            turn = {'id': str(uuid.uuid4()), 'status': 'inProgress', 'turnStartedAtMs': int(time.time()*1000), 'items': [
                {'type': 'userMessage', 'content': [{'type': 'text', 'text': message}]}]}
            current['turns'].append(turn)
            current.update(runtime={'type': 'active'}, activeTurnId=turn['id'])
            def finish():
                turn['status'] = 'completed'
                turn['turnCompletedAtMs'] = int(time.time()*1000)
                turn['items'].append({'type': 'agentMessage', 'text': '已收到补充指令，正在继续核对。\n\n这是一条本地界面测试回复。'})
                current.update(runtime={'type': 'idle'}, activeTurnId=None)
                self.on_change('thread', current['id'])
            timer = threading.Timer(1, finish)
            timer.daemon = True
            timer.start()
        elif kind == 'interrupt':
            self.data.update(runtime={'type': 'idle'}, activeTurnId=None)
        elif kind == 'activate':
            self.cold.update(live=True, needsActivation=False)
        elif kind == 'settings':
            self.data.update(model=body['model'], effort=body['effort'])
        elif kind == 'answer':
            current.update(requests=[], runtime={'type': 'idle'})
        current['revision'] += 1
        self.on_change('thread', body.get('threadId', self.data['id']))
        return {'ok': True, 'threadId': body.get('threadId', self.data['id'])}


class PreviewHandler(Handler):
    def json_reply(self, value, status=200):
        if self.path.startswith('/api/view/') and self.server.engine.bandwidth:
            data = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
            self.send_response(status)
            self.headers_for_response('application/json; charset=utf-8', len(data))
            self.end_headers()
            for start in range(0, len(data), 1024):
                self.wfile.write(data[start:start + 1024])
                self.wfile.flush()
                time.sleep(1024 / self.server.engine.bandwidth)
            return
        if self.path == '/api/action' and value.get('ok') and getattr(self.server.engine, 'drop_ack', False):
            self.close_connection = True
            self.connection.shutdown(2)
            self.connection.close()
            return
        super().json_reply(value, status)

    def do_POST(self):
        if self.path in ('/qa/work-start', '/qa/work-finish', '/qa/usage-changed'):
            self.read_body(4096)
            engine = self.server.engine
            if self.path == '/qa/usage-changed':
                engine.week_remaining = 45
            elif self.path == '/qa/work-start':
                engine.data['turns'].append({'id': 'live-work', 'status': 'inProgress', 'turnStartedAtMs': int(time.time() * 1000),
                    'items': [{'id': 'request', 'type': 'userMessage', 'content': '核对刚收到的补充材料。'},
                              {'id': 'comment', 'type': 'agentMessage', 'phase': 'commentary', 'text': '正在逐项核对补充材料。'}]})
                engine.data['runtime'] = {'type': 'active'}
            elif engine.data['turns'][-1]['id'] == 'live-work':
                turn = engine.data['turns'][-1]
                turn.update(status='completed', finalAssistantStartedAtMs=turn['turnStartedAtMs'] + 15000)
                turn['items'].append({'id': 'reply', 'type': 'agentMessage', 'phase': 'final_answer',
                                      'text': '补充材料全部核对完成。'})
                engine.data['runtime'] = {'type': 'idle'}
            if self.path != '/qa/usage-changed':
                engine.on_change('thread', engine.data['id'])
            return self.json_reply({'synthetic': True})
        if self.path == '/qa/large-history':
            self.read_body(4096)
            engine = self.server.engine
            original = engine.data['turns'][-1]
            earlier = [{'id': 'history-' + str(i), 'status': 'completed', 'items': [
                {'id': 'question', 'type': 'userMessage', 'content': [{'type': 'text', 'text': '历史消息 '+str(i)}]},
                {'id': 'answer', 'type': 'agentMessage', 'text': '这是第 '+str(i)+' 轮的合成历史。'}]} for i in range(75)]
            engine.data['turns'] = earlier + [original]
            # 900MiB logical tool output, shared fixture string, never serialized.
            output = 'SYNTHETIC_LARGE_OUTPUT ' + 'x' * (100 * 1024)
            original['items'][1:1] = [{'id': 'large-tool-' + str(i), 'type': 'commandExecution',
                'command': 'read-only check ' + str(i), 'aggregatedOutput': output,
                'status': 'completed'} for i in range(9216)]
            engine.on_change('thread', engine.data['id'])
            return self.json_reply({'synthetic': True, 'logicalOutputMiB': 900})
        if self.path == '/qa/weak-network':
            self.read_body(4096)
            self.server.engine.bandwidth = 2048
            self.server.engine.on_change('thread', self.server.engine.data['id'])
            return self.json_reply({'synthetic': True, 'bytesPerSecond': 2048})
        if self.path == '/qa/read-failure':
            self.read_body(4096)
            self.server.engine.read_failures = 100000
            self.server.engine.on_change('thread', self.server.engine.data['id'])
            return self.json_reply({'synthetic': True})
        if self.path == '/qa/read-recover':
            self.read_body(4096)
            self.server.engine.read_failures = 0
            self.server.engine.on_change('thread', self.server.engine.data['id'])
            return self.json_reply({'synthetic': True})
        if self.path == '/qa/large-approval':
            self.read_body(4096)
            self.server.engine.data['requests'] = [{'token': 'synthetic-large-approval',
                'method': 'item/fileChange/requestApproval', 'changes': {'data': '合成的文件差异\n' * 1600},
                'canAccept': True, 'availableDecisions': ['accept', 'decline', 'cancel']}]
            self.server.engine.on_change('thread', self.server.engine.data['id'])
            return self.json_reply({'synthetic': True})
        if self.path == '/qa/drop-next-ack':
            self.read_body(4096)
            self.server.engine.drop_ack = True
            return self.json_reply({'synthetic': True})
        if self.path == '/qa/approval':
            self.read_body(4096)
            self.server.engine.data['requests'] = [{'token': 'synthetic-approval',
                'method': 'item/commandExecution/requestApproval', 'reason': '确认后运行只读配置检查。',
                'command': 'python3 tools/check.py --read-only', 'cwd': str(self.server.engine.root),
                'canAccept': True, 'availableDecisions': ['accept', 'decline', 'cancel']}]
            self.server.engine.on_change('thread', self.server.engine.data['id'])
            return self.json_reply({'synthetic': True})
        super().do_POST()

    def do_GET(self):
        if self.path.startswith('/api/view/') and self.server.engine.read_failures:
            self.server.engine.read_failures -= 1
            return self.json_reply({'error': 'fixture_read_failure', 'message': '模拟网络中断，已有内容和草稿已保留'}, 503)
        if self.path == '/qa/status':
            return self.json_reply({'executions': self.server.engine.calls, 'nativeMutations': 0,
                                    'lastAction': self.server.engine.last_action})
        if self.path == '/preview':
            # Synthetic fixture has no native connection, data, credentials or actions.
            proof = self.server.state.issue_ticket('synthetic-qa')
            cookie = self.server.state.redeem(proof['ticket'], proof['instance'])
            self.send_response(HTTPStatus.SEE_OTHER)
            self.headers_for_response('text/plain', 0)
            self.send_header('Location', '/')
            self.send_header('Set-Cookie', self.server.state.COOKIE + '=' + cookie + '; Path=/; HttpOnly; SameSite=Strict')
            self.end_headers()
            return
        super().do_GET()


def workspace_fixture(engine):
    from pdf_fixture import write_pdf
    notes = engine.root / 'output'
    notes.mkdir()
    (notes / '阅读说明.md').write_text('# 合成项目文件\n这段文字用于检查文件预览和真实下载。\n')
    write_pdf(notes / '合成论文.pdf')
    (engine.root / '.hidden-note').write_text('hidden')
    other = engine.root / '交互原型'
    other.mkdir()
    archive = engine.root / '材料归档'
    archive.mkdir()
    engine.extra_projects = [{'projectId': 'prototype', 'label': '交互原型', 'path': str(other)},
                             {'projectId': 'archive', 'label': '材料归档', 'path': str(archive)}]
    engine.cold.update(title='移动端界面实验记录', cwd=str(other), projectId='prototype')
    stamp = int(time.time() * 1000)
    engine.data.update(title='论文方法、实验记录与长标题阅读验证', runtime={
        'type': 'active', 'activeFlags': ['waitingOnUserInput']}, updatedAt=stamp // 1000)
    engine.data['turns'][0].update(turnStartedAtMs=stamp - 300000, turnCompletedAtMs=stamp - 295000)
    engine.data['turns'][0]['items'][-1].update(completedAtMs=stamp - 295500)
    engine.data['requests'] = [{'token': 'synthetic-workspace-question', 'method': 'item/tool/requestUserInput',
        'questions': [
            {'id': 'style', 'header': '稿件顺序', 'question': '这次想先看哪一版？',
             'options': [{'label': '中文稿', 'description': '先核对中文术语。' * 105},
                         {'label': '英文稿', 'description': '先核对英文段落。'}], 'isOther': True},
            {'id': 'note', 'header': '关注点', 'question': '想重点核对哪一段？', 'options': []}
        ]}]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdf', action='store_true')
    parser.add_argument('--long-replies', action='store_true')
    parser.add_argument('--math', action='store_true')
    parser.add_argument('--flowcharts', action='store_true')
    parser.add_argument('--workspace', action='store_true')
    parser.add_argument('--work-folds', action='store_true')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='codex-link-qa-') as temporary:
        state = SecureState(Path(temporary) / 'state', str(uuid.uuid4()))
        engine_root = Path(temporary)
        if args.workspace:
            engine_root = engine_root / 'workspace-project'
            engine_root.mkdir()
        engine = FixtureEngine(engine_root)
        if args.workspace:
            workspace_fixture(engine)
        if args.work_folds:
            turn = engine.data['turns'][0]
            started = int(time.time() * 1000) - 360000
            turn.update(turnStartedAtMs=started, finalAssistantStartedAtMs=started + 73000,
                        turnCompletedAtMs=started + 80500)
            turn['items'].insert(1, {'id': 'progress', 'type': 'agentMessage', 'phase': 'commentary',
                'text': '先核对配置和部署记录，再检查重连。'})
            turn['items'][-1]['phase'] = 'final_answer'
            engine.data['title'] = '部署脚本检查'
        if args.math:
            engine.data['title'] = '数学公式 · 阅读验证'
            engine.data['turns'] = [{'id': TURN, 'status': 'completed', 'items': [
                {'id': 'question', 'type': 'userMessage', 'content': [{'type': 'text', 'text': '行内和独立公式现在能正常显示吗？'}]},
                {'id': 'answer', 'type': 'agentMessage', 'text': r'''可以，公式直接在回复中排版。

### 关系表示

行内公式 \(\mathcal R(\cdot,\cdot)\)，以及关系类型 \(\rho\) 都可以直接阅读。

\[
r = \mathcal R_{\rho}(P_c,P_p), \qquad
T_i \in \operatorname{SE}(3).
\]

### 约束与求解

$$
\begin{aligned}
\min_{\Delta t_i}\quad &\sum_i\|\Delta t_i\|_2^2 \\
\text{s.t.}\quad &d_{ij}(T_i,T_j)\geq 0.
\end{aligned}
$$

分式 $\frac{1}{n}\sum_{i=1}^{n}x_i$、上下标和矩阵也支持：

\[A=\begin{bmatrix}1&0\\0&1\end{bmatrix}.\]

代码中的公式写法保持原样：`\(x_1^2\)`。

```tex
\mathcal R(\cdot,\cdot)
```

价格 $5 和 $10 保留为普通文本。
'''}]}]
        if args.long_replies:
            normal = ('完整回复直接显示，中间内容也可以连续阅读。\n\n' * 200)[:3638]
            long = '### 连续阅读测试\n\n' + ''.join(
                '第 %03d 段：回复会在原位置自动补齐，向下滚动即可继续阅读，不需要打开全文窗口。\n\n' % i
                for i in range(1, 601)) + '**全文结束，600 段均已显示。**'
            engine.data['title'] = '完整回复 · 连续阅读'
            engine.data['turns'] = [
                {'id': TURN, 'status': 'completed', 'items': [
                    {'id': 'normal', 'type': 'agentMessage', 'text': normal}]},
                {'id': 'long-turn', 'status': 'completed', 'items': [
                    {'id': 'long', 'type': 'agentMessage', 'text': long}]}]
        if args.flowcharts:
            engine.data['title'] = '部署与回滚流程'
            engine.data['turns'] = [{'id': TURN, 'status': 'completed', 'items': [
                {'id': 'question', 'type': 'userMessage', 'content': [
                    {'type': 'text', 'text': '把部署和回滚流程画出来。'}]},
                {'id': 'answer', 'type': 'agentMessage', 'text': r'''### 部署与回滚

先核验安装包，然后检查服务响应。

```mermaid
flowchart TD
    A([开始部署]) --> B[校验安装包]
    B --> C{服务正常？}
    C -->|通过| D([完成发布])
    C -->|失败| E[回滚到上一版]
    E -.-> B
```

### 发布顺序

```mermaid
flowchart LR
    A[编译安装包] --> B[验证签名] --> C[安装候选] --> D[小流量验证] --> E[发布新版] --> F[确认回连]
```

如果图的语法不完整，可以直接复制源码。

```mermaid
flowchart TD
    A -->
```

部署后继续观察，指标 \(p_{95}\) 应保持稳定。'''}]}]
        if args.pdf:
            from pdf_fixture import write_pdf
            document = write_pdf(Path(temporary) / '远程阅读_测试.pdf')
            engine.data['title'] = 'PDF文件远程阅读'
            engine.data['turns'] = [{'id': TURN, 'status': 'completed', 'items': [
                {'id': 'question', 'type': 'userMessage', 'content': [{'type': 'text', 'text': '手机上能查看和下载这个PDF吗？'}]},
                {'id': 'answer', 'type': 'agentMessage', 'text': '可以，点文件卡片按页查看，或下载原文件离线阅读。\n\n:codex-file-citation{path="' + str(document) + '" purpose="output"}'}]}]
        web = WebServer(('127.0.0.1', 0), state, engine, ROOT / 'web')
        web.RequestHandlerClass = PreviewHandler
        print('Local: http://127.0.0.1:%d/preview' % web.server_address[1], flush=True)
        try:
            web.serve_forever()
        finally:
            web.server_close()
            state.close()


if __name__ == '__main__':
    main()
