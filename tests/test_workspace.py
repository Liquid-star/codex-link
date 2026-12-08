from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from test_remote_view import Engine, RemoteViews, THREAD, OTHER, TURN, MAX_WIRE, encoded
from test_gateway import link_fixture
from codex_link.native import NativeEngine, usage_summary
from codex_link.project_files import list_directory, open_entry
from codex_link.questions import USER_INPUT, OPTION_PICKER, TOOL_CALL
from codex_link.security import ApiError, SecureState


class WorkspaceFeatureTests(unittest.TestCase):
    def test_questions_keep_long_options_and_are_bound_to_a_pending_request(self):
        prompt = '请选择哪份稿件要先检查。'
        options = [{'label': '英文稿', 'description': '完整说明。' * 700}]
        requests = [{'id': 'done', 'method': USER_INPUT, 'completed': True, 'params': {'questions': []}},
                    {'id': 'other', 'method': USER_INPUT, 'params': {'threadId': OTHER, 'questions': []}},
                    {'id': 7, 'method': USER_INPUT, 'params': {'threadId': THREAD, 'questions': [
                        {'id': 'order', 'question': prompt, 'options': options},
                        {'id': 'private', 'question': '输入回答', 'isSecret': True}]}}]
        engine = Engine(requests=requests)
        views = RemoteViews(engine, 'test')
        page = views.page(THREAD)
        self.assertLessEqual(len(encoded(page)), MAX_WIRE)
        self.assertEqual(1, page['header']['requestCount'])
        request = page['header']['requests'][0]
        self.assertEqual('question', request['type'])
        self.assertNotIn('reviewRequired', request)
        cursor = request['questionCursor']
        result = views.detail(THREAD, cursor)
        self.assertTrue(result['canAnswer'])
        self.assertEqual(options[0]['description'], result['question']['options'][0]['description'])
        self.assertEqual(prompt, result['question']['question'])
        self.assertTrue(views.detail(THREAD, result['next'])['question']['isSecret'])
        with self.assertRaises(ApiError):
            views.detail(OTHER, cursor)
        engine.data['requests'][-1]['completed'] = True
        with self.assertRaises(ApiError) as error:
            views.detail(THREAD, cursor)
        self.assertEqual('request_changed', error.exception.code)

    def test_option_picker_and_waiting_flags_are_visible_without_fabricating_answers(self):
        item = {'id': 'pending-ui', 'type': 'userInputResponse', 'completed': True,
                'questions': [{'question': '曾经问过什么'}], 'answers': {'x': ['do-not-project-secret']}}
        engine = Engine(items=[item], requests=[{'id': 'picker', 'method': OPTION_PICKER,
            'params': {'question': '选择流程', 'options': [{'label': '选项'}]}}])
        engine.data['threadRuntimeStatus'] = {'type': 'active', 'activeFlags': ['waitingOnUserInput']}
        page = RemoteViews(engine, 'test').page(THREAD)
        self.assertEqual('question', page['header']['waiting'])
        self.assertEqual('选择流程', page['header']['requests'][0]['questionForm']['questions'][0]['question'])
        self.assertFalse(page['header']['requests'][0]['questionForm']['canAnswer'])
        wire = encoded(page)
        self.assertNotIn(b'do-not-project-secret', wire)
        self.assertEqual('questionHistory', page['turns'][0]['items'][0]['type'])

    def test_message_timestamps_use_exact_records_and_mark_turn_fallbacks(self):
        start = 1795011000000
        engine = Engine(items=[
            {'id': 'in', 'type': 'userMessage', 'content': []},
            {'id': 'note', 'type': 'agentMessage', 'phase': 'commentary', 'text': '进度'},
            {'id': 'extra', 'type': 'steeringUserMessage', 'content': []},
            {'id': 'out', 'type': 'agentMessage', 'phase': 'final_answer', 'text': '答复'},
            {'id': 'exact', 'type': 'agentMessage', 'phase': 'final_answer', 'text': '独立答复'},
        ])
        engine.data['turns'][0].update(status='completed', turnStartedAtMs=start, durationMs=12000,
                                       agentMessageCompletedAtMsById={'exact': start+11000})
        page = RemoteViews(engine, 'test').page(THREAD)
        times = [row['items'][0].get('time') for row in page['turns']]
        self.assertEqual([{'at': start, 'source': 'turnStart'}, None, None,
                          {'at': start + 12000, 'source': 'turnEnd'},
                          {'at': start + 11000, 'source': 'message'}], times)

    def test_directory_pages_and_files_remain_under_the_selected_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / 'project'
            root.mkdir()
            outside = base / 'outside'
            outside.mkdir()
            (outside / 'other.txt').write_text('private outside')
            (root / '.env').write_text('hidden')
            if os.name != 'nt':
                link_fixture(root / 'outside.txt', outside / 'other.txt')
            link_fixture(root / 'sibling', outside)
            for index in range(85):
                (root / ('entry-%02d.txt' % index)).write_text(str(index))
            first, cursor = list_directory(root, '')
            self.assertEqual(40, len(first))
            found = first[:]
            while cursor:
                page, cursor = list_directory(root, '', cursor)
                found.extend(page)
            self.assertEqual(85, len({entry['name'] for entry in found}))
            for filename in ('outside.txt', 'sibling/other.txt', '.env', '../other.txt', '/other.txt'):
                with self.subTest(filename=filename), self.assertRaises(ApiError):
                    with open_entry(root, filename):
                        pass

    def test_quota_keeps_available_windows_and_excludes_account_identifiers(self):
        value = usage_summary({'accountId': 'never-export', 'rateLimitResetCredits': {'credits': [{'id': 'private'}]},
            'rateLimits': {'limitId': 'codex', 'primary': {'usedPercent': 52, 'windowDurationMins': 10080,
            'resetsAt': 1795212248}, 'secondary': None}})
        self.assertEqual(48, value['windows'][0]['remainingPercent'])
        self.assertEqual(1795212248, value['windows'][0]['resetsAt'])
        self.assertNotIn('private', json.dumps(value))
        self.assertNotIn('never-export', json.dumps(value))

    def test_search_resumes_inside_native_page_without_losing_matches(self):
        engine = self.engine()
        engine.project_cache = []
        chats = [{'id': str(n), 'title': '论文 %d' % n, 'cwd': '/work'} for n in range(38)]
        engine.threads = Mock(side_effect=lambda cursor: {
            'threads': chats[30:] if cursor else chats[:30], 'nextCursor': None if cursor else 'second'})
        first, cursor = engine.search_threads('论文')
        self.assertEqual((None, 20), cursor)
        rest, cursor = engine.search_threads('论文', *cursor)
        self.assertEqual(chats, first + rest)
        self.assertIsNone(cursor)

    def engine(self):
        engine = NativeEngine.__new__(NativeEngine)
        engine.cv = threading.Condition()
        engine.title_updates = {}
        engine.project_cache = []
        engine.reference_host_names = {}
        engine.reference_names = {}
        engine.mention_cache = None
        engine.mention_lock = threading.Lock()
        engine.catalog = {THREAD: {'title': 'Current', 'cwd': '/tmp/root'}, OTHER: {'title': 'Other', 'cwd': '/tmp/root'}}
        engine.states = {THREAD: {'title': 'Current', 'cwd': '/tmp/root', 'threadRuntimeStatus': {'type': 'idle'}}}
        engine.owners = {THREAD: 'owner'}
        engine.generation = 1
        engine.revisions = {}
        engine.stale = set()
        engine.request_secret = b'a'
        engine.async_answer_claims = {}
        engine.question_state = None
        engine.thread_locks = {}
        engine.client = Mock(alive=True)
        engine.client_id = 'local-client'
        engine.client.exchange.return_value = {'resultType': 'success', 'result': {}}
        engine.watch = Mock()
        engine.on_change = Mock()
        engine.tools = Mock()
        return engine

    def test_fork_and_rename_target_existing_chat_and_only_fork_selects_a_child(self):
        engine = self.engine()
        engine.tools.call.return_value = {'threadId': OTHER}
        fork = engine.prepare_action({'kind': 'fork', 'threadId': THREAD}, 'operation-id', Path('/tmp'))
        self.assertEqual(OTHER, engine.execute_action(fork)['threadId'])
        engine.tools.call.assert_called_once_with('fork_thread', {'threadId': THREAD, 'environment': {
            'type': 'same-directory'}}, 'operation-id', timeout=45)
        engine.tools.call.reset_mock()
        engine.tools.call.return_value = {'title': '新的名字'}
        rename = engine.prepare_action({'kind': 'rename', 'threadId': THREAD, 'title': ' 新的名字 '}, 'rename-id', Path('/tmp'))
        self.assertEqual('新的名字', engine.execute_action(rename)['title'])
        self.assertEqual('新的名字', engine.thread_title(THREAD, engine.states[THREAD]))
        engine.tools.call.assert_called_once_with('set_thread_title', {'threadId': THREAD, 'source': 'codex',
            'title': '新的名字'}, 'rename-id', timeout=25)
        engine.client.exchange.assert_not_called()

    def test_new_chat_uses_the_selected_native_project(self):
        engine = self.engine()
        engine.project_cache = [{'projectId': 'first', 'path': '/tmp/first'}, {'projectId': 'chosen', 'path': '/tmp/chosen'}]
        engine.tools.call.return_value = {'threadId': OTHER, 'hostId': 'local'}
        body = {'kind': 'new', 'projectId': 'chosen', 'text': '核对这份项目记录'}
        pending = engine.prepare_action(body, 'create-id', Path('/tmp'))
        self.assertEqual(OTHER, engine.execute_action(pending)['threadId'])
        engine.tools.call.assert_called_once_with('create_thread', {'prompt': body['text'], 'target': {
            'type': 'project', 'projectId': 'chosen', 'environment': {'type': 'local'}}}, 'create-id', timeout=45)
        engine.projects = Mock()
        with self.assertRaises(ApiError) as error:
            engine.prepare_action(dict(body, projectId='missing'), 'other-id', Path('/tmp'))
        self.assertEqual('bad_project', error.exception.code)
        self.assertEqual(1, engine.tools.call.call_count)

    def test_onboarding_answer_uses_native_user_input_and_rejects_stale_or_invalid_choice(self):
        engine = self.engine()
        raw = {'id': 37, 'method': TOOL_CALL, 'params': {'threadId': THREAD, 'tool': 'request_onboarding_input',
            'arguments': {'questions': [{'id': 'one', 'question': '选择', 'options': [{'label': '甲'}, {'label': '乙'}]}]}}}
        engine.states[THREAD]['requests'] = [raw]
        body = {'kind': 'answer', 'threadId': THREAD, 'requestToken': engine._request_token(THREAD, raw),
                'answers': {'one': ['甲']}}
        prepared = engine.prepare_action(body, 'test-id', Path('/tmp'))
        self.assertTrue(engine.execute_action(prepared)['ok'])
        call = engine.client.exchange.call_args.args[0]
        self.assertEqual('thread-follower-submit-user-input', call['method'])
        self.assertEqual({'answers': {'one': {'answers': ['甲']}}}, call['params']['response'])
        invalid = engine.prepare_action(dict(body, answers={'one': ['丙']}), 'bad-id', Path('/tmp'))
        with self.assertRaises(ApiError) as error:
            engine.execute_action(invalid)
        self.assertEqual('bad_answers', error.exception.code)
        engine.states[THREAD]['requests'] = [dict(raw, completed=True)]
        with self.assertRaises(ApiError):
            engine.execute_action(prepared)
        self.assertEqual(1, engine.client.exchange.call_count)

    def test_async_questions_use_normal_message_transport_and_render_replies(self):
        from codex_link.questions import ASYNC_TOOL, async_replies
        for active in (True, False):
            with self.subTest(active=active):
                engine = self.engine()
                state = engine.states[THREAD]
                state['threadRuntimeStatus'] = {'type': 'active' if active else 'idle'}
                prompt = '请选择验证方式'
                call_id = 'call_example123'
                question_id = json.dumps([ASYNC_TOOL, call_id, 0], separators=(',', ':'))
                turn = {'id': TURN, 'status': 'inProgress' if active else 'completed',
                        'items': [{'id': call_id, 'type': 'agentMessage', 'text': prompt,
                                   'delivery': 'async', 'phase': 'final_answer',
                                   'questions': [{'title': prompt, 'options': ['甲', '乙']}]}]}
                state['turns'] = [turn]
                engine.remote_state = Mock(return_value={'state': state, 'live': True, 'loading': False})
                views = RemoteViews(engine, 'async-question-test')
                card, = views.page(THREAD)['header']['requests']
                self.assertTrue(card['questionForm']['canAnswer'])
                self.assertTrue(card['questionForm']['canSkip'])
                public, = card['questionForm']['questions']
                self.assertEqual(question_id, public['id'])
                self.assertTrue(public['isOther'])
                self.assertEqual(['甲', '乙'], [option['label'] for option in public['options']])
                body = {'kind': 'answer', 'threadId': THREAD, 'requestToken': card['token'],
                        'answers': {question_id: ['仅测试回答']}}
                prepared = engine.prepare_action(body, 'async-answer-id', Path('/tmp'))
                self.assertTrue(engine.execute_action(prepared)['ok'])
                sent = engine.client.exchange.call_args.args[0]
                expected = 'thread-follower-steer-turn' if active else 'thread-follower-start-turn'
                self.assertEqual(expected, sent['method'])
                inputs = sent['params']['input'] if active else sent['params']['turnStart']['request']['input']
                acknowledged = {'id': 'async-answer', 'type': 'userMessage', 'content': inputs}
                parsed, = async_replies(acknowledged)
                self.assertEqual({'questionItemId': question_id, 'question': prompt, 'answer': '仅测试回答'}, parsed)
                with self.assertRaises(ApiError) as duplicate:
                    engine.prepare_action(body, 'second-answer-id', Path('/tmp'))
                self.assertEqual('request_changed', duplicate.exception.code)
                self.assertEqual(1, engine.client.exchange.call_count)

                engine.async_answer_claims.clear()
                turn['items'].append(acknowledged)
                view = views.page(THREAD)
                self.assertEqual([], view['header']['requests'])
                history, = [item for row in view['turns'] for item in row['items'] if item['type'] == 'questionHistory']
                self.assertEqual([prompt], history['questions'])
                self.assertTrue(history['completed'])
                self.assertNotIn('仅测试回答', json.dumps(view, ensure_ascii=False))

    def test_old_async_question_retires_on_a_new_turn(self):
        engine = self.engine()
        state = engine.states[THREAD]
        question = {'id': 'call_old_question', 'type': 'agentMessage',
                    'questions': [{'title': '先前的问题', 'options': ['甲']}]}
        state['turns'] = [{'id': TURN, 'status': 'completed', 'items': [question]}]
        engine.remote_state = Mock(return_value={'state': state, 'live': True})
        views = RemoteViews(engine, 'old-question')
        card, = views.page(THREAD)['header']['requests']
        body = {'kind': 'answer', 'threadId': THREAD, 'requestToken': card['token'], 'decision': 'skip'}
        with tempfile.TemporaryDirectory() as folder, closing(SecureState(Path(folder), 'old-question')) as secure:
            engine.question_state = secure
            prepared = engine.prepare_action(body, 'skip-old', Path(folder))
            state['threadRuntimeStatus'] = {'type': 'active', 'activeFlags': []}
            state['turns'].append({'id': OTHER, 'status': 'inProgress', 'items': []})
            header = views.page(THREAD)['header']
            self.assertEqual(OTHER, header['activeTurnId'])
            self.assertEqual([], header['requests'])
            self.assertIsNone(header['waiting'])
            with self.assertRaises(ApiError) as stale:
                engine.execute_action(prepared)
            self.assertEqual('request_changed', stale.exception.code)
            with self.assertRaises(ApiError) as old:
                engine.prepare_action(body, 'skip-after-turn-changed', Path(folder))
            self.assertEqual('request_changed', old.exception.code)
            engine.client.exchange.assert_not_called()

    def test_skipping_async_question_survives_reconnect_without_sending_a_reply(self):
        engine = self.engine()
        state = engine.states[THREAD]
        questions = [{'id': 'call_' + suffix, 'type': 'agentMessage',
                      'questions': [{'title': suffix, 'options': ['甲']}]}
                     for suffix in ('kept', 'skipped')]
        state['turns'] = [{'id': TURN, 'status': 'completed', 'items': questions}]
        engine.remote_state = Mock(return_value={'state': state, 'live': True})
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            engine.question_state = SecureState(directory, 'before-reconnect')
            views = RemoteViews(engine, 'before-reconnect')
            try:
                skipped, kept = views.page(THREAD)['header']['requests']
                body = {'kind': 'answer', 'threadId': THREAD, 'requestToken': skipped['token'], 'decision': 'skip'}
                self.assertTrue(engine.execute_action(engine.prepare_action(body, 'skip-async', directory))['ok'])
                engine.client.exchange.assert_not_called()
                engine.on_change.assert_called_once_with('thread', THREAD)
                self.assertEqual([kept], views.page(THREAD)['header']['requests'])
            finally:
                engine.question_state.close()
            engine.question_state = SecureState(directory, 'after-reconnect')
            try:
                engine.generation += 1
                header = RemoteViews(engine, 'after-reconnect').page(THREAD)['header']
                self.assertEqual(['kept'], [r['questionForm']['questions'][0]['question'] for r in header['requests']])
            finally:
                engine.question_state.close()

    def test_skip_blocking_question_uses_native_empty_answers_and_excludes_approvals(self):
        engine = self.engine()
        questions = [{'id': 'selection', 'question': '请选一个', 'options': [{'label': '甲'}]}]
        request = {'id': 37, 'method': USER_INPUT, 'params': {'threadId': THREAD, 'questions': questions}}
        state = engine.states[THREAD]
        state['requests'] = [request]
        body = {'kind': 'answer', 'threadId': THREAD, 'requestToken': engine._request_token(THREAD, request),
                'decision': 'skip'}
        prepared = engine.prepare_action(body, 'skip-native', Path('/tmp'))
        self.assertTrue(engine.execute_action(prepared)['ok'])
        call = engine.client.exchange.call_args.args[0]
        self.assertEqual('thread-follower-submit-user-input', call['method'])
        self.assertEqual({'requestId': 37, 'conversationId': THREAD, 'response': {'answers': {}}}, call['params'])
        for method in (OPTION_PICKER, 'item/commandExecution/requestApproval'):
            with self.subTest(method=method):
                other = dict(request, method=method)
                state['requests'] = [other]
                with self.assertRaises(ApiError) as denied:
                    engine.prepare_action(dict(body, requestToken=engine._request_token(THREAD, other)),
                                          'invalid-skip', Path('/tmp'))
                self.assertEqual('bad_decision', denied.exception.code)
        self.assertEqual(1, engine.client.exchange.call_count)

    def test_utf8_model_catalog_lists_visible_models_and_admits_settings(self):
        engine = self.engine()
        state = engine.states[THREAD]
        state.update(latestModel='current', latestReasoningEffort='medium')
        engine.tools.call.return_value = {'projects': []}
        visible_name = '可选模型 \\U0001f680'
        visible = {'slug': 'available', 'visibility': 'list', 'display_name': visible_name,
                   'supported_reasoning_levels': [{'effort': 'high'}]}
        hidden = {'slug': 'internal', 'visibility': 'hide'}
        body = {'kind': 'settings', 'threadId': THREAD, 'model': 'available', 'effort': 'high',
                'expectedModel': 'current', 'expectedEffort': 'medium'}
        with tempfile.TemporaryDirectory() as folder:
            profile = Path(folder)
            cache = profile / '.codex' / 'models_cache.json'
            cache.parent.mkdir()
            cache.write_text(json.dumps({'models': [visible, hidden]}, ensure_ascii=False), encoding='utf-8')
            with patch.object(Path, 'home', return_value=profile):
                result = engine.projects()
                self.assertEqual([{'id': 'available', 'name': visible_name, 'efforts': [{'effort': 'high'}]}],
                                 result['models'])
                prepared = engine.prepare_action(body, 'model-choice', profile)
                self.assertTrue(engine.execute_action(prepared)['ok'])
                native = engine.client.exchange.call_args.args[0]
                self.assertEqual('thread-follower-update-thread-settings', native['method'])
                self.assertEqual({'model': 'available', 'effort': 'high'}, native['params']['threadSettings'])
                self.assertEqual({'ifEffortEquals': 'medium', 'ifModelEquals': 'current'},
                                 native['params']['condition'])
                for changes, expected in (({'model': 'internal'}, 'bad_model'),
                                          ({'effort': 'low'}, 'bad_effort'),
                                          ({'expectedModel': 'old'}, 'settings_changed')):
                    with self.subTest(changes=changes), self.assertRaises(ApiError) as error:
                        engine.prepare_action(dict(body, **changes), 'invalid-settings', profile)
                    self.assertEqual(expected, error.exception.code)

    def test_references_deliver_native_context_and_visible_message_separately(self):
        engine = self.engine()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '结果.md').write_text('local file')
            engine.project_root = Mock(return_value=root)
            body = {'kind': 'send', 'threadId': THREAD, 'text': '检查这个结果', 'references': [OTHER, THREAD, OTHER],
                    'projectFiles': ['结果.md'], 'expectedTurnId': None}
            prepared = engine.prepare_action(body, 'send-id', root)
            self.assertTrue(engine.execute_action(prepared)['ok'])
            frame = engine.client.exchange.call_args.args[0]
            sent = frame['params']['turnStart']['request']['input'][0]['text']
            self.assertIn('"hostId": "local", "threadId": "' + OTHER + '"', sent)
            self.assertEqual(1, sent.count(OTHER))
            self.assertIn(json.dumps(str(root / '结果.md'), ensure_ascii=False), sent)
            fixture = Engine(items=[{'id': 'msg', 'type': 'userMessage', 'content': [{'type': 'text', 'text': sent}]}])
            projected = RemoteViews(fixture, 'test').page(THREAD)['turns'][0]['items'][0]
            self.assertEqual('检查这个结果', projected['content'][0]['text'])
            self.assertEqual({'projectFile', 'chatReference'}, {ref['type'] for ref in projected['references']})

    def test_remote_mentions_discover_sender_hosts_and_search_past_recent_results(self):
        engine = self.engine()
        engine.models = Mock(return_value=[])
        remote = 'ssh:development-host'
        project_only = 'remote-control:studio'
        result = {'id': OTHER, 'kind': 'codex', 'hostId': remote, 'title': '远程校对'}
        def native(tool, arguments, **_):
            if tool == 'list_projects':
                return {'projects': [{'hostId': remote, 'hostDisplayName': 'Windows'},
                                     {'hostId': project_only, 'hostDisplayName': 'Mac'}]}
            if arguments['mode'] == 'recent':
                return {'pinnedThreads': [result], 'threads': [result,
                    dict(result, kind='chatgpt'), dict(result, hostId='local'),
                    dict(result, hostId='with\nnewline'), dict(result, id='bad')]}
            self.assertEqual(remote, arguments['hostId'])
            if not arguments.get('cursor'):
                return {'threads': [dict(result, title='First recent chat')], 'nextCursor': 'older'}
            return {'threads': [dict(result, hostId='local'), result], 'nextCursor': None}
        engine.tools.call.side_effect = native
        engine.projects()
        catalog = engine.mention_catalog()
        self.assertEqual({remote, project_only}, {host['id'] for host in catalog['hosts']})
        self.assertEqual([{'id': OTHER, 'hostId': remote, 'hostLabel': 'Windows', 'title': '远程校对'}],
                         catalog['threads'])
        self.assertEqual((catalog['threads'], None), engine.search_threads('校对', host=remote))

    def test_remote_reference_keeps_the_exact_host_even_for_the_same_thread_id(self):
        engine = self.engine()
        remote = 'ssh:secondary'
        target = {'hostId': remote, 'threadId': OTHER}
        engine.reference_host_names[remote] = '另一台电脑'
        engine.tools.call.return_value = {'thread': {'id': OTHER, 'hostId': remote, 'kind': 'codex', 'title': '对面的聊天'}}
        body = {'kind': 'send', 'threadId': THREAD, 'text': '对照这个会话', 'references': [OTHER, target, target],
                'expectedTurnId': None}
        prepared = engine.prepare_action(body, 'ref-id', Path('/tmp'))
        engine.tools.call.assert_called_once_with('read_thread', {**target, 'turnLimit': 1,
                                                 'includeOutputs': False, 'maxOutputCharsPerItem': 0},
                                                 timeout=36 if os.name == 'nt' else 6)
        self.assertTrue(engine.execute_action(prepared)['ok'])
        frame = engine.client.exchange.call_args.args[0]
        sent = frame['params']['turnStart']['request']['input'][0]['text']
        self.assertEqual([{'hostId': 'local', 'threadId': OTHER}, target], json.loads(sent.splitlines()[2]))
        fixture = Engine(items=[{'id': 'msg', 'type': 'userMessage', 'content': [{'type': 'text', 'text': sent}]}])
        fixture.reference_label = engine.reference_label
        projected = RemoteViews(fixture, 'test').page(THREAD)['turns'][0]['items'][0]
        self.assertEqual('对照这个会话', projected['content'][0]['text'])
        self.assertEqual({'type':'chatReference','threadId':OTHER,'hostId':remote,
                          'hostLabel':'另一台电脑','title':'对面的聊天'}, projected['references'][1])
        engine.tools.call.return_value['thread']['hostId'] = 'local'
        with self.assertRaises(ApiError) as error:
            engine.prepare_action(body, 'failed-ref', Path('/tmp'))
        self.assertEqual('reference_unavailable', error.exception.code)
        self.assertEqual(1, engine.client.exchange.call_count)

    def test_dropped_file_reaches_the_native_turn_as_a_file_reference(self):
        engine = self.engine()
        with tempfile.TemporaryDirectory() as tmp:
            uploads = Path(tmp) / 'uploads'
            identity = '1' * 32
            directory = uploads / 'documents' / identity
            directory.mkdir(parents=True)
            name = '草稿 阅读.md'
            path = directory / name
            path.write_text('synthetic document')
            body = {'kind': 'send', 'threadId': THREAD, 'text': '', 'expectedTurnId': None,
                    'uploadedFiles': [{'id': identity, 'name': name}]}
            prepared = engine.prepare_action(body, 'send-file-id', uploads)
            self.assertTrue(engine.execute_action(prepared)['ok'])
            sent = engine.client.exchange.call_args.args[0]['params']['turnStart']['request']['input']
            self.assertEqual('text', sent[0]['type'])
            self.assertIn(json.dumps(str(path), ensure_ascii=False), sent[0]['text'])
            for bad_name in ('../secret', 'missing.txt'):
                with self.assertRaises(ApiError):
                    engine.prepare_action(dict(body, uploadedFiles=[{'id': identity, 'name': bad_name}]), 'bad', uploads)
            if os.name == 'nt':
                outside = Path(tmp) / 'other'
                outside.mkdir()
                link_fixture(directory / 'symlink.md', outside)
            else:
                link_fixture(directory / 'symlink.md', path)
            with self.assertRaises(ApiError):
                engine.prepare_action(dict(body, uploadedFiles=[{'id': identity, 'name': 'symlink.md'}]), 'bad', uploads)
