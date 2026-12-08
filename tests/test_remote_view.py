"""Remote-scale behavior, approval integrity and host-update compatibility."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'server'), str(ROOT / 'tools')]
from codex_link.native import NativeEngine, apply_patches
from codex_link.presentation import RemoteViews, MAX_WIRE, encoded, text_chunk
from codex_link.file_citations import strip_citations
from codex_link.security import ApiError
from check_backend import check

if os.name != 'nt':
    from install_backend import install

THREAD = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'
TURN = '33333333-3333-4333-8333-333333333333'


def delegated_output(text, identity='forwarded', namespace='codex_app', name='send_message_to_thread'):
    escaped = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    return {'id': identity, 'type': 'functionCallOutput', 'name': name, 'namespace': namespace,
            'output': f'<codex_delegation>\n<source_thread_id>{OTHER}</source_thread_id>\n'
                      f'<input>{escaped}</input>\n</codex_delegation>'}


class Engine:
    def __init__(self, items=None, requests=None):
        self.data = {'title': '大记录验证', 'cwd': '/tmp/project', 'threadRuntimeStatus': {'type': 'idle'},
            'turns': [{'turnId': TURN, 'items': items or []}], 'requests': requests or []}
        self.live = True
        self.generation = 1
        self.owners = {THREAD: 'owner-1'}
        self.catalog = {}
        self.request_secret = b'test-only-request-secret'
        self.states = {THREAD: self.data}
    _turns = staticmethod(NativeEngine._turns)
    _request_token = NativeEngine._request_token
    def remote_state(self, thread):
        return {'state': self.data, 'live': self.live, 'loading': False}


class VirtualHugeText(str):
    """A virtual single 900MiB value; no 900MiB allocation or wire transfer."""
    def __len__(self):
        return 900 * 1024 * 1024
    def __getitem__(self, key):
        if not isinstance(key, slice):
            return 'x'
        start, end, step = key.indices(len(self))
        return 'x' * len(range(start, end, step))
    def __deepcopy__(self, memo):
        raise AssertionError('A remote page must not copy the raw huge output')


class RemoteViewTest(unittest.TestCase):
    def test_cross_chat_outputs_remain_visible_when_work_is_collapsed_and_continue_exactly(self):
        # The first encoded entity straddles the projected page's character limit.
        body = 'x' * 3998 + '& <tag> &lt; 中文🟢\n' * 800 + '末尾'
        forwarded = delegated_output(body)
        forwarded['startedAtMs'] = 1795000000023
        unrelated = delegated_output('此工具结果保持折叠', identity='unrelated', namespace='different_tool')
        engine = Engine([{'id': 'p', 'type': 'reasoning', 'summary': ['工作过程']}, unrelated, forwarded,
                         {'id': 'a', 'type': 'agentMessage', 'text': '原生回复', 'phase': 'final_answer'}])
        engine.data['turns'][0]['status'] = 'completed'
        views = RemoteViews(engine, 'test')
        initial = views.page(THREAD)
        self.assertLessEqual(len(encoded(initial)), MAX_WIRE)
        self.assertNotIn(b'<codex_delegation>', encoded(initial))
        work, row, answer = initial['turns']
        self.assertTrue(work['work']['finished'])
        self.assertEqual(work['items'][0]['count'], 2)
        self.assertNotIn('work', row)
        message = row['items'][0]
        self.assertEqual(message['type'], 'userMessage')
        self.assertEqual(message['content'][0]['text'], body[:3998])
        self.assertEqual(message['delegation'], {'sourceThreadId': OTHER, 'partial': False})
        self.assertEqual(message['time'], {'at': 1795000000023, 'source': 'message'})
        self.assertEqual(answer['items'][0]['text'], '原生回复')

        for start, prefix in ((message['body']['next'], message['content'][0]['text']), (message['detail'], '')):
            chunks, cursor = [prefix], start
            while cursor:
                chunk = views.detail(THREAD, cursor)
                self.assertLessEqual(len(encoded(chunk)), MAX_WIRE)
                chunks.append(chunk['text'])
                cursor = chunk['next']
            self.assertEqual(''.join(chunks), body)
        updated = delegated_output('更新后的消息')
        engine.data['turns'][0]['items'][2] = updated
        delta = views.page(THREAD, since=initial['revision'])
        self.assertEqual(delta['mode'], 'delta')
        self.assertEqual(delta['upserts'][0]['items'][0]['content'][0]['text'], '更新后的消息')
        with self.assertRaisesRegex(ApiError, '回复已更新'):
            views.detail(THREAD, message['body']['next'])

    def test_legacy_prompt_wrappers_and_native_history_truncation(self):
        legacy = {'id': 'legacy', 'type': 'userMessage', 'content': [
            {'type': 'text', 'text': delegated_output('保留 < 字符')['output']}]}
        partial = delegated_output('a &lt; b', identity='partial')
        clipped = partial['output'].split('</input>', 1)[0]
        partial['output'] = {'text': clipped + ' &am', 'truncated': True}
        cloud = delegated_output('ignored', identity='cloud', namespace='cloud_threads', name='send_message')
        cloud['output'] = cloud['output'].replace('ignored',
            '<codex_delegation_content version="1"><source_orbit_id>synthetic-orbit</source_orbit_id>'
            '<task>跨端 &amp; 任务</task></codex_delegation_content>')
        broken = delegated_output('普通 < 文本', identity='broken')
        broken['output'] = broken['output'].removesuffix('</codex_delegation>')
        views = RemoteViews(Engine([legacy, partial, cloud, broken]), 'test')
        legacy, partial, cloud, broken = [row['items'][0] for row in views.page(THREAD)['turns']]
        self.assertEqual(legacy['content'][0]['text'], '保留 < 字符')
        self.assertEqual(partial['content'][0]['text'], 'a &lt; b ')
        self.assertTrue(partial['delegation']['partial'])
        self.assertEqual(cloud['content'][0]['text'], '跨端 & 任务')
        self.assertNotIn('sourceThreadId', cloud['delegation'])
        self.assertEqual(broken['type'], 'activityGroup')

    def test_cold_history_hydrates_only_matching_delegated_prompts(self):
        target = delegated_output('匹配的协作消息')
        extra = delegated_output('不在原页的协作消息', identity='absent')
        unrelated = {'id': 'tool', 'type': 'commandExecution', 'aggregatedOutput': '只保留在电脑'}
        baseline = {key: value for key, value in target.items() if key != 'output'}
        page = [{'id': TURN, 'items': [{'id': 'tool', 'type': 'commandExecution'}, baseline]}]
        calls = []

        def read(tool, arguments, timeout):
            calls.append((tool, arguments, timeout))
            return {'turns': [{'id': OTHER, 'items': [delegated_output('另一个轮次')]},
                              {'id': TURN, 'items': [unrelated, target, extra]}]}

        adapter = SimpleNamespace(tools=SimpleNamespace(call=read))
        args = {'turnLimit': 2, 'cursor': 'test-page', 'includeOutputs': False, 'maxOutputCharsPerItem': 8000}
        NativeEngine._read_delegated_prompts(adapter, page, args)
        self.assertEqual(calls, [('read_thread', {**args, 'includeOutputs': True}, 12)])
        self.assertEqual(page[0]['items'][1], target)
        self.assertEqual(page[0]['items'][0], {'id': 'tool', 'type': 'commandExecution'})
        NativeEngine._read_delegated_prompts(adapter, page, args)
        self.assertEqual(len(calls), 1)

    def test_work_folds_across_page_boundaries_and_keeps_results_public_in_the_chat(self):
        items = [{'id': 'ask', 'type': 'userMessage',
                  'content': [{'type': 'localImage', 'path': '/tmp/project/user-image.png'}]}]
        items += [{'id': 'progress-' + str(index), 'type': 'agentMessage', 'phase': 'commentary',
                   'text': '正在核对 ' + str(index)} for index in range(31)]
        items += [{'id': 'tool', 'type': 'commandExecution', 'command': 'read report'},
                  {'id': 'preview', 'type': 'imageView', 'path': '/tmp/browser-check/screenshot.png'},
                  {'id': 'answer', 'type': 'agentMessage', 'phase': 'final_answer', 'text': '完整答复'},
                  {'id': 'output', 'type': 'agentMessage', 'phase': 'commentary',
                   'text': '已生成 :codex-file-citation{path="/tmp/project/result.pdf"}'}]
        engine = Engine(items)
        native_turn = engine.data['turns'][0]
        native_turn.update(status='inProgress', turnStartedAtMs=1795000000000)
        page = RemoteViews(engine, 'test')
        live = page.page(THREAD)
        work = next(row['work'] for row in live['turns'] if row.get('work'))
        self.assertFalse(work['finished'])
        self.assertNotIn('durationMs', work)
        preview = next(row for row in live['turns'] if row['id'].endswith('/preview'))
        self.assertEqual(preview['items'][0]['type'], 'imageView')
        self.assertEqual(preview['work'], work)
        self.assertNotIn('work', live['turns'][-1])
        self.assertEqual('完整答复', live['turns'][-2]['items'][0]['text'])
        self.assertNotIn('work', live['turns'][-2])
        self.assertEqual('result.pdf', live['turns'][-1]['items'][0]['files'][0]['name'])
        native_turn.update(status='completed', finalAssistantStartedAtMs=1795000073000, durationMs=78000)
        delta = page.page(THREAD, since=live['revision'])
        settled = [row['work'] for row in delta['upserts'] if row.get('work')]
        self.assertTrue(settled)
        self.assertTrue(all(value == {'id': work['id'], 'finished': True, 'durationMs': 73000} for value in settled))
        older = page.page(THREAD, cursor=delta['header']['historyCursor'])
        self.assertEqual(settled[0], next(row['work'] for row in older['turns'] if row.get('work')))
        self.assertNotIn('work', older['turns'][0])
        self.assertEqual(older['turns'][0]['items'][0]['content'][0]['type'], 'localImage')
        self.assertLessEqual(len(encoded(delta)), MAX_WIRE)
        native_turn.pop('finalAssistantStartedAtMs')
        historical = page.page(THREAD)
        self.assertEqual(78000, next(row['work']['durationMs'] for row in historical['turns'] if row.get('work')))

    def test_final_pdf_card_survives_long_answer_without_loading_the_file(self):
        path = '/tmp/project/中文 阅读版.pdf'
        text = '长答案内容。' * 30000 + '\n:codex-file-citation{path=' + json.dumps(path) + ' purpose="output"}'
        views = RemoteViews(Engine([{'id': 'answer', 'type': 'agentMessage', 'text': text}]), 'instance-test')
        page = views.page(THREAD)
        answer = page['turns'][0]['items'][0]
        self.assertEqual(path, answer['files'][0]['path'])
        self.assertEqual('pdf', answer['files'][0]['kind'])
        self.assertEqual(len(text), answer['textLength'])
        self.assertNotIn('codex-file-citation', answer['text'])
        self.assertNotIn('tail', answer)
        self.assertLessEqual(len(encoded(page)), MAX_WIRE)

    def test_3638_character_reply_is_complete_in_chat_without_detail(self):
        text = ('完整回复，包括中间的内容。' * 400)[:3638]
        views = RemoteViews(Engine([{'id': 'answer', 'type': 'agentMessage', 'text': {'text': text}}]), 'test')
        item = views.page(THREAD)['turns'][0]['items'][0]
        self.assertEqual(text, item['text'])
        self.assertNotIn('body', item)
        self.assertNotIn('detail', item)
        self.assertNotIn('tail', item)

    def test_long_reply_continues_exactly_including_whitespace_and_code(self):
        text = '```python\n' + ('print("你好 🟢")  \n' * 2200) + '```\n\n最终结论。\n'
        # Put a native citation across the first chunk's usual boundary.
        baseline = RemoteViews(Engine([{'id': 'a', 'type': 'agentMessage', 'text': text}]), 'test')
        boundary = baseline.page(THREAD)['turns'][0]['items'][0]['body']['offset']
        text = text[:boundary - 7] + ':codex-file-citation{path="/tmp/project/a.pdf" purpose="output"}' + text[boundary - 7:]
        views = RemoteViews(Engine([{'id': 'a', 'type': 'agentMessage', 'text': text}]), 'test')
        item = views.page(THREAD)['turns'][0]['items'][0]
        content, cursor, offset = item['text'], item['body']['next'], item['body']['offset']
        count = 0
        while cursor:
            result = views.detail(THREAD, cursor)
            self.assertLess(len(encoded(result)), 33000)
            self.assertEqual(item['body']['version'], result['version'])
            self.assertGreater(result['offset'], offset)
            self.assertNotIn('codex-file-citation', result['text'])
            content += result['text']
            cursor, offset = result['next'], result['offset']
            count += 1
        self.assertGreater(count, 1)
        self.assertEqual(len(text), offset)
        self.assertEqual(strip_citations(text, trim=False), content)

    def test_continuation_rejects_edited_text_and_owner_change(self):
        original = '开始\n' + '原文中间\n' * 6000 + '结束'
        engine = Engine([{'id': 'a', 'type': 'agentMessage', 'text': original}])
        views = RemoteViews(engine, 'test')
        def cursor():
            return views.page(THREAD)['turns'][0]['items'][0]['body']['next']
        for changed in [original + '新内容', original[:15000] + '改' + original[15001:]]:
            engine.data['turns'][0]['items'][0]['text'] = original
            token = cursor()
            engine.data['turns'][0]['items'][0]['text'] = changed
            with self.assertRaises(ApiError) as error:
                views.detail(THREAD, token)
            self.assertEqual('message_changed', error.exception.code)
        token = cursor()
        engine.generation += 1
        with self.assertRaises(ApiError):
            views.detail(THREAD, token)
        with self.assertRaises(ApiError):
            views.detail(OTHER, token)

    def test_single_virtual_900mib_reply_is_not_eagerly_copied_or_hashed(self):
        engine = Engine([{'id': 'huge', 'type': 'agentMessage', 'text': VirtualHugeText('virtual')}])
        views = RemoteViews(engine, 'test')
        page = views.page(THREAD)
        self.assertLess(len(encoded(page)), MAX_WIRE)
        item = page['turns'][0]['items'][0]
        self.assertEqual(900 * 1024 * 1024, item['textLength'])
        result = views.detail(THREAD, item['body']['next'])
        self.assertLess(len(encoded(result)), 33000)
        self.assertTrue(result['next'])
        self.assertLess(result['offset'], 25000)

    def test_900mib_aggregate_outputs_are_never_in_initial_or_delta(self):
        output = 'DO_NOT_SEND_RAW_OUTPUT' + 'x' * (100 * 1024)
        items = [{'id': 'tool-' + str(i), 'type': 'commandExecution', 'command': 'check ' + str(i),
                  'aggregatedOutput': output, 'status': 'completed'} for i in range(9216)]
        items += [{'id': 'answer', 'type': 'agentMessage', 'text': '完成'}]
        engine = Engine(items)
        views = RemoteViews(engine, 'instance-test')
        initial = views.page(THREAD)
        wire = encoded(initial)
        self.assertLessEqual(len(wire), MAX_WIRE)
        self.assertNotIn(b'DO_NOT_SEND_RAW_OUTPUT', wire)
        self.assertEqual(9216, initial['turns'][0]['items'][0]['count'])
        engine.data['turns'][0]['items'][-1] = {'id': 'answer', 'type': 'agentMessage', 'text': '完成。'}
        delta = views.page(THREAD, since=initial['revision'])
        self.assertEqual('delta', delta['mode'])
        self.assertEqual(1, len(delta['upserts']))
        self.assertLess(len(encoded(delta)), 4000)

    def test_single_virtual_900mib_output_is_chunked_on_demand(self):
        huge = VirtualHugeText('virtual')
        engine = Engine([{'id': 'huge', 'type': 'commandExecution', 'aggregatedOutput': huge}])
        views = RemoteViews(engine, 'instance-test')
        page = views.page(THREAD)
        self.assertLess(len(encoded(page)), 4000)
        listing = views.detail(THREAD, page['turns'][0]['items'][0]['detail'])
        detail = views.detail(THREAD, listing['entries'][0]['detail'])
        self.assertLessEqual(len(encoded(detail)), 30000)
        self.assertTrue(detail['next'])
        tail, more = text_chunk(huge, len(huge) - 10)
        self.assertEqual('x' * 10 + '\n', tail)
        self.assertFalse(more)

    def test_messages_and_one_turn_history_are_paged_without_gaps(self):
        items = [{'id': 'm' + str(i), 'type': 'agentMessage', 'text': '消息' + str(i)} for i in range(117)]
        views = RemoteViews(Engine(items), 'instance-test')
        page = views.page(THREAD)
        found = [turn['id'] for turn in page['turns']]
        while page['header']['historyCursor']:
            page = views.page(THREAD, cursor=page['header']['historyCursor'])
            self.assertLessEqual(len(encoded(page)), MAX_WIRE)
            found = [turn['id'] for turn in page['turns']] + found
        self.assertEqual([TURN + '/m' + str(i) for i in range(117)], found)

    def test_tool_list_is_paged_and_details_are_lazy(self):
        items = [{'id': str(i), 'type': 'mcpToolCall', 'result': {'_meta': {'url': 'data:' + 'x' * 200000},
                  'content': [{'text': 'output-' + str(i)}]}} for i in range(50)]
        views = RemoteViews(Engine(items), 'instance-test')
        page = views.page(THREAD)
        cursor = page['turns'][0]['items'][0]['detail']
        found = []
        while cursor:
            result = views.detail(THREAD, cursor)
            self.assertLessEqual(len(result['entries']), 16)
            found.extend(item['id'] for item in result['entries'])
            cursor = result['next']
        self.assertEqual(50, len(found))
        detail = views.detail(THREAD, result['entries'][0]['detail'])
        self.assertNotIn('data:', detail['text'])
        self.assertIn('output-', detail['text'])

    def test_cursor_is_bound_to_thread_purpose_instance_and_mac(self):
        views = RemoteViews(Engine(), 'instance-test')
        token = views.token(THREAD, 'history', anchor='a')
        for candidate, thread, kind in [(token, OTHER, 'history'), (token, THREAD, 'detail'),
                                        (token[:-1] + ('a' if token[-1] != 'a' else 'b'), THREAD, 'history')]:
            with self.assertRaises(ApiError):
                views.untoken(candidate, thread, kind)
        with self.assertRaises(ApiError):
            RemoteViews(Engine(), 'instance-new').untoken(token, THREAD, 'history')

    def test_new_owner_resets_view_instead_of_applying_old_delta(self):
        engine = Engine([{'id': 'a', 'type': 'agentMessage', 'text': 'hello'}])
        views = RemoteViews(engine, 'instance-test')
        first = views.page(THREAD)
        engine.generation += 1
        second = views.page(THREAD, since=first['revision'])
        self.assertEqual('reset', second['mode'])
        self.assertNotEqual(first['epoch'], second['epoch'])

    def test_utf8_header_and_many_pending_approvals_share_one_wire_budget(self):
        requests = [{'id': i, 'method': 'item/commandExecution/requestApproval',
                     'params': {'command': '🟢' * 850}} for i in range(8)]
        items = [{'id': str(i), 'type': 'agentMessage', 'text': '🟢' * 2000} for i in range(50)]
        page = RemoteViews(Engine(items, requests), 'instance-test').page(THREAD)
        self.assertLessEqual(len(encoded(page)), MAX_WIRE)
        self.assertEqual(8, len(page['header']['requests']))
        self.assertTrue(page['turns'])

    def test_large_approval_requires_lossless_review_including_data_fields(self):
        changes = {'data': '修改内容' * 4000, 'base64': 'literal-permission', '_meta': {'important': 'must show'}}
        request = {'id': 'r', 'method': 'item/fileChange/requestApproval', 'params': {'changes': changes}}
        engine = Engine(requests=[request])
        views = RemoteViews(engine, 'instance-test')
        preview = views.page(THREAD)['header']['requests'][0]
        self.assertTrue(preview['reviewRequired'])
        body = {'decision': 'accept', 'requestToken': preview['token']}
        with self.assertRaises(ApiError):
            views.check_approval(THREAD, body)
        cursor, text, final = preview['detail'], '', None
        while cursor:
            final = views.detail(THREAD, cursor)
            text += final['text']
            cursor = final['next']
            self.assertLessEqual(len(encoded(final)), MAX_WIRE)
        self.assertEqual(changes, json.loads(text)['changes'])
        self.assertTrue(final['canAccept'])
        body['reviewToken'] = final['reviewToken']
        views.check_approval(THREAD, body)

    def test_changed_derived_diff_invalidates_approval_preview_and_receipt(self):
        item = {'id': 'file', 'type': 'fileChange', 'changes': {'path': 'a', 'diff': 'a' * 9000}}
        request = {'id': 'r', 'method': 'item/fileChange/requestApproval',
                   'params': {'turnId': TURN, 'itemId': 'file'}}
        engine = Engine([item], [request])
        views = RemoteViews(engine, 'instance-test')
        preview = views.page(THREAD)['header']['requests'][0]
        cursor = preview['detail']
        while cursor:
            detail = views.detail(THREAD, cursor)
            cursor = detail['next']
        previous = preview['token']
        item['changes']['diff'] = 'new diff' * 2000
        self.assertNotEqual(previous, engine._request_token(THREAD, request))
        with self.assertRaises(ApiError):
            views.detail(THREAD, preview['detail'])

    def test_cold_details_are_marked_partial(self):
        engine = Engine([{'id': 'c', 'type': 'commandExecution', 'command': 'check'}])
        engine.live = False
        views = RemoteViews(engine, 'instance-test')
        page = views.page(THREAD)
        listing = views.detail(THREAD, page['turns'][0]['items'][0]['detail'])
        detail = views.detail(THREAD, listing['entries'][0]['detail'])
        self.assertTrue(detail['partial'])
        self.assertTrue(page['header']['needsActivation'])

    def test_transactional_patches_share_unchanged_heavy_output(self):
        output = VirtualHugeText('virtual')
        state = {'turns': [{'items': [{'text': 'a'}, {'aggregatedOutput': output}]}], 'runtime': 'idle'}
        new = apply_patches(state, [{'op': 'replace', 'path': ['turns', 0, 'items', 0, 'text'], 'value': 'ab'}])
        self.assertEqual('a', state['turns'][0]['items'][0]['text'])
        self.assertIs(output, new['turns'][0]['items'][1]['aggregatedOutput'])
        with self.assertRaises((ValueError, KeyError)):
            apply_patches(state, [{'op': 'replace', 'path': ['runtime'], 'value': 'active'},
                                  {'op': 'remove', 'path': ['missing']}])
        self.assertEqual('idle', state['runtime'])


@unittest.skipIf(os.name == 'nt', 'The backend installer uses Linux services and paths')
class UpdateTest(unittest.TestCase):
    def archive(self, root, version, client=3, protocol=2):
        data = ('# component ' + version).encode()
        manifest = {'version': version, 'protocol': protocol, 'minimumAndroidCode': client,
                    'files': {'server/service.py': hashlib.sha256(data).hexdigest()}}
        path = root / (version + '-' + str(client) + '.zip')
        with zipfile.ZipFile(path, 'w') as bundle:
            bundle.writestr('server/service.py', data)
            bundle.writestr('manifest.json', json.dumps(manifest))
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def test_compatible_newer_host_is_reused_without_apk_rollback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = root / 'managed'
            new, new_hash = self.archive(root, '0.3.0')
            install(new, new_hash, base)
            self.assertEqual('ready', check(base, minimum='0.2.0', client=3))
            old, old_hash = self.archive(root, '0.2.0')
            result = install(old, old_hash, base)
            self.assertTrue(result['keptNewer'])
            self.assertEqual(new_hash[:20], (base / 'current').resolve().name)

    def test_preflight_install_race_does_not_downgrade_new_host(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = root / 'managed'
            self.assertEqual('install', check(base))
            new, new_hash = self.archive(root, '0.4.0')
            install(new, new_hash, base)
            old, old_hash = self.archive(root, '0.2.0')
            install(old, old_hash, base)
            self.assertEqual(new_hash[:20], (base / 'current').resolve().name)

    def test_incompatible_client_or_modified_release_is_not_replaced_silently(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = root / 'managed'
            archive, checksum = self.archive(root, '0.3.0', client=4)
            install(archive, checksum, base)
            self.assertEqual('incompatible', check(base, client=3))
            self.assertEqual('ready', check(base, client=4))
            (base / 'current/server/service.py').write_text('tampered')
            self.assertEqual('incompatible', check(base, client=4))


if __name__ == '__main__':
    unittest.main()
