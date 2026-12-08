import copy
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
import threading
import unittest
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'server'), str(ROOT / 'tools')]
from codex_link.http_server import FLOW_ENGINE, WebServer, MATH_ASSETS, archived_work_image_path
from codex_link.native import NativeEngine, apply_patches
from codex_link.security import ApiError, SecureState, private_directory
from preview_fixture import FixtureEngine, THREAD, TURN

if os.name != 'nt':
    from install_backend import install


def assert_private(test, path, mode):
    if os.name != 'nt':
        test.assertEqual(mode, stat.S_IMODE(path.stat().st_mode))
        return
    import win32security
    from codex_link.windows_ipc import current_sid
    security = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION)
    acl = security.GetSecurityDescriptorDacl()
    test.assertEqual(current_sid(), security.GetSecurityDescriptorOwner())
    test.assertEqual(1, acl.GetAceCount())
    test.assertEqual(current_sid(), acl.GetAce(0)[2])


def link_fixture(link, target):
    if os.name != 'nt':
        link.symlink_to(target, target_is_directory=target.is_dir())
        return link
    import _winapi
    if target.is_dir():
        _winapi.CreateJunction(str(target), str(link))
        return link
    _winapi.CreateJunction(str(target.parent), str(link))
    return link / target.name


class SecureStateTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.state = SecureState(self.temporary.name, 'test-instance')

    def tearDown(self):
        self.state.close()
        self.temporary.cleanup()

    def test_ticket_single_use_and_instance(self):
        proof = self.state.issue_ticket()
        with self.assertRaises(ApiError):
            self.state.redeem(proof['ticket'], 'wrong-instance')
        cookie = self.state.redeem(proof['ticket'], proof['instance'])
        session = self.state.session(cookie)
        self.state.check_csrf(cookie, session['csrf'])
        with self.assertRaises(ApiError):
            self.state.check_csrf(cookie, 'wrong-csrf')
        with self.assertRaises(ApiError):
            self.state.redeem(proof['ticket'], proof['instance'])

    def test_invalid_proofs_cannot_lock_valid_ticket(self):
        for index in range(65):
            with self.assertRaises(ApiError):
                self.state.redeem('x' * 43, 'test-instance')
        proof = self.state.issue_ticket()
        self.assertTrue(self.state.redeem(proof['ticket'], proof['instance']))

    def test_action_deduplication_conflict_and_crash_recovery(self):
        identity = str(uuid.uuid4())
        self.assertIsNone(self.state.claim_action(identity, {'kind': 'send'}))
        with self.assertRaises(ApiError):
            self.state.claim_action(identity, {'kind': 'send'})
        self.state.finish_action(identity, {'httpStatus': 409, 'data': {'rejected': True}})
        self.assertEqual(409, self.state.lookup_action(identity, {'kind': 'send'})['httpStatus'])
        with self.assertRaises(ApiError):
            self.state.lookup_action(identity, {'kind': 'different'})
        pending = str(uuid.uuid4())
        self.state.claim_action(pending, {'kind': 'new'})
        self.state.close()
        self.state = SecureState(self.temporary.name, 'new-instance')
        self.assertEqual('uncertain', self.state.action_status(pending)['state'])

    def test_private_state_modes(self):
        assert_private(self, Path(self.temporary.name), 0o700)
        assert_private(self, Path(self.temporary.name) / 'private.sqlite3', 0o600)


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.state = SecureState(self.root / 'state', 'http-test-instance')
        self.engine = FixtureEngine(self.root / 'project')
        self.engine.root.mkdir()
        self.web = WebServer(('127.0.0.1', 0), self.state, self.engine, ROOT / 'web')
        self.thread = threading.Thread(target=self.web.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.web.server_address[1]
        self.origin = 'http://127.0.0.1:' + str(self.port)
        proof = self.state.issue_ticket()
        self.cookie = self.state.COOKIE + '=' + self.state.redeem(proof['ticket'], proof['instance'])
        self.csrf = self.state.session(self.cookie.split('=', 1)[1])['csrf']

    def tearDown(self):
        self.web.shutdown()
        self.web.server_close()
        self.state.close()
        self.temporary.cleanup()

    def request(self, path, method='GET', value=None, headers=None, authenticated=True):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        fields = {'Host': '127.0.0.1:' + str(self.port)}
        if authenticated:
            fields.update(Cookie=self.cookie, Origin=self.origin, **{'X-CSRF-Token': self.csrf})
        fields.update(headers or {})
        body = value if isinstance(value, bytes) else json.dumps(value) if value is not None else None
        if body is not None and not isinstance(body, bytes):
            fields['Content-Type'] = 'application/json'
        connection.request(method, path, body, fields)
        response = connection.getresponse()
        data = response.read()
        result = (response.status, dict(response.getheaders()), data)
        connection.close()
        return result

    def test_image_preview_is_bounded_and_original_remains_available(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Optional thumbnail provider is not installed')
        from urllib.parse import urlencode
        image = self.engine.root / 'large-preview-test.png'
        Image.new('RGB', (4096, 3072), '#557755').save(image)
        query = urlencode({'thread': THREAD, 'path': str(image)})
        status, headers, body = self.request('/api/media?' + query + '&preview=1')
        self.assertEqual(200, status)
        self.assertEqual('image/jpeg', headers['Content-Type'])
        self.assertLessEqual(len(body), 65536)
        status, headers, original = self.request('/api/media?' + query)
        self.assertEqual(200, status)
        self.assertEqual(image.read_bytes(), original)

    def test_mention_catalog_and_pagination_use_authenticated_native_host_scope(self):
        from urllib.parse import urlencode
        host = 'native:ssh-box'
        entry = {'id': THREAD, 'title': '远程会话', 'hostId': host}
        self.engine.mention_catalog = lambda: {'hosts': [{'id': host, 'label': '另一台电脑'}], 'threads': [entry]}
        calls = []
        def search(term, cursor, offset, **kwargs):
            calls.append((term, cursor, offset, kwargs))
            return [entry], ('next-page', 1) if not cursor else None
        self.engine.search_threads = search
        discovery = '/api/thread-search?scope=mentions'
        self.assertEqual(401, self.request(discovery, authenticated=False)[0])
        self.assertEqual([entry], json.loads(self.request(discovery)[2])['threads'])
        route = discovery + '&' + urlencode({'hostId': host, 'q': '远程'})
        first = json.loads(self.request(route)[2])
        next_query = '&' + urlencode({'cursor': first['nextCursor']})
        self.assertEqual(200, self.request(route + next_query)[0])
        self.assertEqual(400, self.request(route.replace('native%3Assh-box', 'local') + next_query)[0])
        self.assertEqual([('远程', None, 0, {'host': host}), ('远程', 'next-page', 1, {'host': host})], calls)

    def test_chat_arm64_download_is_bounded_and_checksummed(self):
        import hashlib
        from unittest.mock import patch
        from urllib.parse import urlencode, unquote, urlsplit
        payload = b'PK' + b'x' * 58
        path = self.engine.root / '构建 (arm64) #1.apk'
        path.write_bytes(payload)
        self.engine.data['turns'][0]['items'].append(
            {'type': 'agentMessage', 'id': 'package-1', 'phase': 'final_answer',
             'text': '[APK](<' + path.as_posix() + '>)'})
        view = json.loads(self.request('/api/view/' + THREAD)[2])
        message = next(item for row in view['turns'] for item in row['items'] if item.get('text', '').startswith('[APK]'))
        if os.name == 'nt':
            self.assertEqual('[APK](' + path.as_uri() + ')', message['text'])
            requested = unquote(urlsplit(path.as_uri()).path)
        else:
            requested = path.as_posix()
        route = '/api/media?' + urlencode({'thread': THREAD, 'path': requested})
        with patch('codex_link.http_server.MAX_FILE_BYTES', 40), patch('codex_link.http_server.MAX_CHAT_DOWNLOAD_BYTES', 80):
            code, headers, result = self.request(route)
            self.assertEqual((200, payload), (code, result))
            self.assertEqual('application/octet-stream', headers['Content-Type'])
            self.assertEqual(hashlib.sha256(payload).hexdigest(), headers['X-Content-SHA256'])
            self.assertIn('attachment', headers['Content-Disposition'])
            self.assertEqual(401, self.request(route, authenticated=False)[0])
            self.assertEqual(413, self.request(route + '&preview=1')[0])
            code, _, chunk = self.request(route, headers={'Range': 'bytes=0-2'})
            self.assertEqual((206, payload[:3]), (code, chunk))
            path.write_bytes(b'Z' * 81)
            self.assertEqual(413, self.request(route)[0])

    def test_previews_follow_user_image_inputs_in_the_referencing_chat(self):
        from urllib.parse import unquote, urlencode, urlsplit
        from preview_fixture import COLD
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Optional thumbnail provider is not installed')
        image = self.web.uploads / ('a' * 32 + '.png')
        Image.new('RGB', (128, 96), '#357461').save(image)
        attachment = {'type': 'localImage', 'path': str(image)}
        url = '/api/media?' + urlencode({'thread': THREAD, 'path': str(image)})
        self.assertEqual(403, self.request(url + '&preview=1')[0])
        for turn in (
            {'id': 'supplement', 'items': [
                {'type': 'steeringUserMessage', 'content': [attachment]}]},
            {'id': 'pending', 'params': {'input': [attachment]}, 'items': []},
        ):
            with self.subTest(turn=turn['id']):
                self.engine.data['turns'] = [turn]
                status, headers, preview = self.request(url + '&preview=1')
                self.assertEqual((200, 'image/jpeg'), (status, headers['Content-Type']))
                self.assertTrue(preview.startswith(b'\xff\xd8\xff'))
                status, _, original = self.request(url)
                self.assertEqual(200, status)
                self.assertEqual(image.read_bytes(), original)
                self.assertEqual(403, self.request(url.replace(THREAD, COLD) + '&preview=1')[0])

        if os.name == 'nt':
            code, _, raw = self.request('/api/view/' + THREAD)
            self.assertEqual(200, code)
            projected = [c['path'] for row in json.loads(raw)['turns'] for item in row.get('items', [])
                         for c in item.get('content', []) if c.get('type') == 'localImage']
            self.assertTrue(projected)
            self.assertEqual({image.as_uri()}, set(projected))
            mobile_path = unquote(urlsplit(projected[0]).path)
            route = '/api/media?' + urlencode({'thread': THREAD, 'path': mobile_path})
            self.assertEqual(200, self.request(route + '&preview=1')[0])
            self.assertEqual(image.read_bytes(), self.request(route)[2])
            self.assertEqual(403, self.request(route.replace(THREAD, COLD))[0])

        # Two existing decoders can be busy briefly when the page loads.
        slots = self.web.preview_slots
        slots.acquire()
        slots.acquire()
        free_decoder = threading.Timer(.15, slots.release)
        free_decoder.start()
        try:
            self.assertEqual(200, self.request(url + '&preview=1')[0])
        finally:
            free_decoder.join()
            slots.release()

    def test_archived_work_screenshot_requires_the_exact_thread_reference(self):
        from urllib.parse import urlencode
        from preview_fixture import COLD
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Optional thumbnail provider is not installed')
        source = str(self.root / 'removed-qa' / 'working-image.png')
        if os.name == 'nt':
            source = str(self.engine.root / 'working-image.png')
        self.engine.data['turns'][0]['items'].append({'type': 'imageView', 'id': 'work-shot', 'path': source})

        def url(thread, raw):
            return '/api/media?' + urlencode({'thread': thread, 'path': raw})

        self.assertEqual(404, self.request(url(THREAD, source))[0])
        for identity in (THREAD, COLD):
            saved = self.web.work_images / archived_work_image_path(identity, source)
            private_directory(saved.parent)
            Image.new('RGB', (100, 80), '#31548a').save(saved)
            saved.chmod(0o600)
        original = self.web.work_images / archived_work_image_path(THREAD, source)
        code, headers, preview = self.request(url(THREAD, source) + '&preview=1')
        self.assertEqual((200, 'image/jpeg'), (code, headers['Content-Type']))
        self.assertTrue(preview.startswith(b'\xff\xd8\xff'))
        code, headers, data = self.request(url(THREAD, source), headers={'Range': 'bytes=0-15'})
        self.assertEqual((206, 'image/png'), (code, headers['Content-Type']))
        self.assertEqual(original.read_bytes()[:16], data)
        self.assertEqual(403, self.request(url(COLD, source))[0])
        self.assertEqual(401, self.request(url(THREAD, source), authenticated=False)[0])
        self.assertEqual(404, self.request(url(THREAD, source.replace('working-image', 'other')))[0])
        if os.name == 'nt':
            import ntsecuritycon
            import win32security
            acl = win32security.ACL()
            acl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_GENERIC_READ,
                                    win32security.CreateWellKnownSid(win32security.WinWorldSid, None))
            win32security.SetNamedSecurityInfo(str(original), win32security.SE_FILE_OBJECT,
                                               win32security.DACL_SECURITY_INFORMATION, None, None, acl, None)
        else:
            original.chmod(0o644)
        self.assertEqual(403, self.request(url(THREAD, source))[0])

    def test_host_origin_csrf_and_auth(self):
        self.assertEqual(401, self.request('/api/session', authenticated=False)[0])
        self.assertEqual(403, self.request('/api/session', headers={'Host': 'evil.invalid'})[0])
        self.assertEqual(403, self.request('/api/session', headers={'Origin': 'https://evil.invalid'})[0])
        body = {'kind': 'send', 'actionId': str(uuid.uuid4()), 'text': 'hello'}
        self.assertEqual(403, self.request('/api/action', 'POST', body, {'X-CSRF-Token': ''})[0])
        self.assertEqual(0, self.engine.calls)

    def test_post_bootstrap_is_clean_and_one_use(self):
        proof = self.state.issue_ticket()
        status, headers, body = self.request('/api/open', 'POST', proof, authenticated=False)
        self.assertEqual(303, status)
        self.assertEqual('/', headers['Location'])
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        self.assertIn('SameSite=Strict', headers['Set-Cookie'])
        self.assertNotIn(proof['ticket'], headers['Location'])
        self.assertEqual(401, self.request('/api/open', 'POST', proof, authenticated=False)[0])

    def test_math_assets_are_local_whitelisted_and_keep_strict_csp(self):
        for asset in MATH_ASSETS:
            status, headers, data = self.request('/' + asset, authenticated=False)
            self.assertEqual(200, status, asset)
            self.assertEqual((ROOT / 'web' / asset).read_bytes(), data)
            self.assertIn("script-src 'self'", headers['Content-Security-Policy'])
            self.assertIn("style-src 'self'", headers['Content-Security-Policy'])
            self.assertNotIn('unsafe-inline', headers['Content-Security-Policy'])
            if asset.endswith('.woff2'):
                self.assertEqual('font/woff2', headers['Content-Type'])
            self.assertEqual('public, max-age=300', headers['Cache-Control'])
        status, headers, body = self.request('/math.js', authenticated=False)
        self.assertEqual(200, status)
        self.assertEqual('no-store', headers['Cache-Control'])
        status, _, html = self.request('/')
        self.assertLess(html.index(b'katex.min.js'), html.index(b'/math.js'))
        self.assertLess(html.index(b'/math.js'), html.index(b'/app.js'))
        self.assertNotIn(b'https://', html)

    def test_math_static_routes_do_not_expose_files_outside_asset_list(self):
        for path in ('/vendor/katex-0.19.1/../../server/service.py',
                     '/vendor/katex-0.19.1/fonts/../../NOTICE.json',
                     '/vendor/katex-0.19.1/fonts/missing.woff2',
                     '/vendor/katex-0.19.1/fonts/KaTeX_Main-Regular.ttf',
                     '/vendor/katex-0.19.1/private.sqlite3'):
            self.assertEqual(404, self.request(path)[0], path)

    def test_flowchart_assets_are_same_origin_and_large_worker_code_can_use_gzip(self):
        code, headers, html = self.request('/')
        self.assertEqual(200, code)
        self.assertIn(b'/flowchart.js', html)
        self.assertNotIn(FLOW_ENGINE.encode(), html)
        for path in ('flowchart.js', 'flowchart-worker.js', FLOW_ENGINE):
            code, headers, body = self.request('/' + path, headers={'Accept-Encoding': 'gzip'}, authenticated=False)
            self.assertEqual(200, code)
            self.assertIn("script-src 'self'; style-src 'self'", headers['Content-Security-Policy'])
            self.assertNotIn('unsafe-inline', headers['Content-Security-Policy'])
            if path == FLOW_ENGINE:
                self.assertEqual('Accept-Encoding', headers['Vary'])
                self.assertEqual('gzip', headers['Content-Encoding'])
                body = gzip.decompress(body)
            self.assertEqual((ROOT / 'web' / path).read_bytes(), body)
        self.assertEqual(404, self.request('/vendor/mermaid-flow-1.1.3/extra.js')[0])

    def test_project_files_inherit_auth_and_plain_preview(self):
        from urllib.parse import urlencode
        source = '<script>should stay text</script>\n'
        (self.engine.root / 'example.html').write_bytes(source.encode('utf-8'))
        base = '/api/files?' + urlencode({'thread': THREAD})
        self.assertEqual(401, self.request(base, authenticated=False)[0])
        self.assertEqual('example.html', json.loads(self.request(base)[2])['entries'][0]['name'])
        query = '?' + urlencode({'thread': THREAD, 'project': 1, 'path': 'example.html'})
        status, headers, data = self.request('/api/file-text' + query)
        self.assertEqual(200, status)
        self.assertIn('application/json', headers['Content-Type'])
        self.assertEqual(source, json.loads(data)['text'])
        status, headers, data = self.request('/api/media' + query)
        self.assertEqual(200, status)
        self.assertIn('attachment', headers['Content-Disposition'])
        self.assertEqual('application/octet-stream', headers['Content-Type'])

    def test_action_cache_precedes_native_state_and_preserves_status(self):
        body = {'kind': 'send', 'actionId': str(uuid.uuid4()), 'text': 'hello'}
        self.assertEqual(200, self.request('/api/action', 'POST', body)[0])
        self.assertEqual(200, self.request('/api/action', 'POST', body)[0])
        self.assertEqual(1, self.engine.calls)
        self.assertEqual(1, self.engine.prepare_calls)
        self.engine.fail = 'settings_changed'
        body['actionId'] = str(uuid.uuid4())
        self.assertEqual(409, self.request('/api/action', 'POST', body)[0])
        self.assertEqual(409, self.request('/api/action', 'POST', body)[0])
        self.assertEqual(2, self.engine.calls)

    def test_post_dispatch_unknown_result_is_not_cached_as_rejection(self):
        for failure in ['native_response_changed', 'native_rejected', 'delivery_uncertain']:
            self.engine.fail = failure
            identity = str(uuid.uuid4())
            self.request('/api/action', 'POST', {'actionId': identity, 'kind': 'new', 'text': 'test',
                                                 'projectId': 'fixture-project'})
            self.assertEqual('uncertain', self.state.action_status(identity)['state'])

    def test_media_symlink_escape_and_html_attachment(self):
        outside = self.root / 'other' / 'outside.txt'
        outside.parent.mkdir()
        outside.write_text('outside')
        link = link_fixture(self.engine.root / 'escape', outside)
        from urllib.parse import urlencode
        route = '/api/media?' + urlencode({'thread': THREAD, 'path': str(link)})
        self.assertEqual(403, self.request(route)[0])
        (self.engine.root / 'report.html').write_text('<script>bad()</script>')
        route = '/api/media?' + urlencode({'thread': THREAD, 'path': 'report.html'})
        status, headers, data = self.request(route)
        self.assertEqual(200, status)
        self.assertEqual('attachment', headers['Content-Disposition'].split(';', 1)[0])
        self.assertEqual('application/octet-stream', headers['Content-Type'])
        self.assertIn("script-src 'self'", headers['Content-Security-Policy'])

    def test_html_preview_packages_project_assets_and_limits_attachment_scope(self):
        import base64
        from urllib.parse import urlencode
        folder = self.engine.root / 'report'
        folder.mkdir()
        script = b'document.body.dataset.ready = "yes"'
        (folder / 'report.js').write_bytes(script)
        (folder / '.private.js').write_text('hidden')
        (folder.parent / 'outside.js').write_text('outside')
        link_fixture(folder / 'linked.js', folder.parent / 'outside.js')
        page = b'<script src="report.js"></script><script src=".private.js"></script>'
        page += b'<script src="../outside.js"></script><script src="linked.js"></script>'
        name = 'report (1).html'
        (folder / name).write_bytes(page)
        url = '/api/html-preview?' + urlencode({'thread': THREAD, 'path': 'report/' + name, 'project': '1'})
        self.assertEqual(401, self.request(url, authenticated=False)[0])
        status, headers, body = self.request(url)
        self.assertEqual(200, status)
        self.assertEqual('isolated-html-v1', headers['X-Codex-Link-Preview'])
        self.assertTrue(headers['Content-Security-Policy'].startswith("sandbox allow-scripts;"))
        self.assertIn("connect-src 'none'", headers['Content-Security-Policy'])
        self.assertIn(b'data:text/javascript;base64,' + base64.b64encode(script), body)
        self.assertEqual(1, body.count(b';base64,'))
        self.assertEqual((200, b''), self.request(url, method='HEAD')[::2])
        self.web.downloads = self.root / 'Downloads'
        self.web.downloads.mkdir()
        attachment = self.web.downloads / name
        attachment.write_bytes(page)
        (attachment.parent / 'report.js').write_bytes(script)
        self.engine.data['turns'][0]['items'].append({'type': 'userMessage', 'content': [
            {'type': 'text', 'text': f'# Files mentioned by the user:\n\n## {name}: {attachment}\n\n## My request:\n查看文件'}]})
        url = '/api/html-preview?' + urlencode({'thread': THREAD, 'path': str(attachment)})
        self.assertEqual((200, page), self.request(url)[::2])

    def test_upload_requires_real_supported_image_magic(self):
        import base64
        body = {'name': 'bad.png', 'data': base64.b64encode(b'<svg>test</svg>').decode()}
        self.assertEqual(400, self.request('/api/upload', 'POST', body)[0])
        body['data'] = base64.b64encode(b'\x89PNG\r\n\x1a\nfixture').decode()
        status, _, data = self.request('/api/upload', 'POST', body)
        self.assertEqual(200, status)
        identity = json.loads(data)['id']
        assert_private(self, self.web.uploads / identity, 0o600)

    def test_document_stream_is_private_and_downloadable_only_from_its_chat(self):
        from urllib.parse import quote, urlencode
        from codex_link.native import message_with_references
        from preview_fixture import COLD
        name = '附件 阅读.bin'
        content = b'\x00\xff\x99abc' * 15000
        headers = {'Content-Type': 'application/octet-stream', 'X-File-Name': quote(name)}
        upload = '/api/upload-file'
        self.assertEqual(403, self.request(upload, 'POST', content, dict(headers, **{'X-CSRF-Token': ''}))[0])
        self.assertEqual(400, self.request(upload, 'POST', content, dict(headers, **{'X-File-Name': '..%2Fescape'}))[0])
        self.assertEqual(413, self.request(upload, 'POST', b'', dict(headers, **{'Content-Length': str(12 * 1024 * 1024 + 1)}))[0])
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            connection.request('POST', upload, content[:32], dict(headers, Cookie=self.cookie, Origin=self.origin,
                               **{'X-CSRF-Token': self.csrf, 'Content-Length': str(len(content))}))
            connection.sock.shutdown(socket.SHUT_WR)
            self.assertEqual(400, connection.getresponse().status)
        finally:
            connection.close()
        self.assertEqual([], list(self.web.documents.iterdir()))
        status, _, body = self.request(upload, 'POST', content, headers)
        self.assertEqual(200, status)
        record = json.loads(body)
        path = self.web.documents / record['id'] / name
        self.assertEqual(name, record['name'])
        self.assertEqual(len(content), record['size'])
        self.assertEqual(content, path.read_bytes())
        assert_private(self, path, 0o600)
        assert_private(self, path.parent, 0o700)
        self.assertEqual([path.parent], list(self.web.documents.iterdir()))
        url = '/api/media?' + urlencode({'thread': THREAD, 'path': str(path), 'download': '1'})
        self.assertEqual(403, self.request(url)[0])
        self.engine.data['turns'][0]['items'].insert(0, {'id': 'attachment', 'type': 'userMessage', 'content': [
            {'type': 'text', 'text': message_with_references('阅读这份附件', [], [{'path': str(path), 'name': name}])}]})
        status, headers, body = self.request(url)
        self.assertEqual(200, status)
        self.assertEqual(content, body)
        self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
        self.assertEqual(403, self.request(url.replace(THREAD, COLD))[0])


class NativeStateTest(unittest.TestCase):
    def engine(self, state):
        engine = NativeEngine.__new__(NativeEngine)
        engine.cv = threading.Condition(threading.RLock())
        engine.catalog = {}
        engine.revisions = {THREAD: 7}
        engine.owners = {THREAD: 'test-owner'}
        engine.states = {THREAD: state}
        engine.stale = set()
        engine.generation = 1
        engine.thread_locks = {}
        engine.request_secret = b'fixture-secret'
        return engine

    def test_overlay_preserves_older_items_and_user_input(self):
        state = {'turnHistory': {'kind': 'canonical', 'history': {'isComplete': True,
            'entitiesByKey': {'k': {'turnId': TURN, 'params': {'input': [{'type': 'text', 'text': 'hello'}]},
                'items': [{'id': 'one', 'type': 'agentMessage', 'text': 'first'}, {'id': 'two', 'type': 'agentMessage', 'text': 'old'}]}},
            'islands': [{'entries': [{'value': 'k'}]}]}},
            'turns': [{'turnId': TURN, 'items': [{'id': 'two', 'text': 'updated'}]}]}
        value = NativeEngine._turns(state)[0]
        self.assertEqual(['first', 'updated'], [item['text'] for item in value['items']])
        self.assertEqual('hello', value['params']['input'][0]['text'])

    def test_transition_does_not_reuse_stale_inprogress_turn(self):
        state = {'threadRuntimeStatus': {'type': 'active'}, 'turns': [
            {'turnId': TURN, 'status': 'inProgress', 'items': []}, {'turnId': None, 'status': 'inProgress', 'items': []}]}
        value = self.engine(state)._normalize(THREAD, state)
        self.assertIsNone(value['activeTurnId'])
        self.assertTrue(value['transitioning'])

    def test_send_rechecks_admission_and_approvals_before_dispatch(self):
        state = {'threadRuntimeStatus': {'type': 'active'}, 'turns': [{'turnId': None, 'status': 'inProgress', 'items': []}]}
        engine = self.engine(state)
        prepared = {'kind': 'send', 'body': {}, 'identity': str(uuid.uuid4()), 'threadId': THREAD,
                    'owner': 'test-owner', 'generation': 1, 'activeTurnId': None}
        with self.assertRaises(ApiError) as caught:
            engine.execute_action(prepared)
        self.assertEqual('turn_starting', caught.exception.code)
        state.update(threadRuntimeStatus={'type': 'idle'}, requests=[{'id': 1}])
        with self.assertRaises(ApiError) as caught:
            engine.execute_action(prepared)
        self.assertEqual('pending_request', caught.exception.code)

    def test_patch_is_transactional_and_history_incomplete_marked(self):
        source = {'items': [1, 2], 'name': 'old'}
        value = apply_patches(source, [{'op': 'replace', 'path': ['items', 1], 'value': 3}])
        self.assertEqual([1, 3], value['items'])
        self.assertEqual([1, 2], source['items'])
        state = {'turnHistory': {'kind': 'canonical', 'history': {'isComplete': False}}, 'turns': []}
        self.assertTrue(self.engine(state)._normalize(THREAD, state)['earlierHistory'])


@unittest.skipIf(os.name == 'nt', 'The backend installer uses Linux services and paths')
class InstallerTest(unittest.TestCase):
    def test_checksum_and_traversal_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'bad.zip'
            with zipfile.ZipFile(archive, 'w') as bundle:
                bundle.writestr('../outside', 'bad')
            checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
            for expected in ['0' * 64, checksum]:
                with self.assertRaises(ValueError):
                    install(archive, expected, root / 'install')
            self.assertFalse((root / 'outside').exists())


if __name__ == '__main__':
    unittest.main()
