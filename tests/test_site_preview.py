from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest

import test_gateway as gateway


class Website(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def dispatch(self):
        self.server.received.append((self.command, self.path, self.headers.get('Host'),
                                     self.headers.get('Origin'), self.headers.get('Cookie')))
        if self.command == 'POST':
            body = self.rfile.read(int(self.headers['Content-Length']))
        else:
            body = b'fixture website'
        self.send_response(303 if self.path.startswith('/redirect') else 200)
        if self.path == '/redirect-same':
            self.send_header('Location', self.server.origin + '/sub/route?q=4')
        if self.path == '/redirect-away':
            self.send_header('Location', self.server.alternate + '/status')
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Set-Cookie', 'local_website=fixture; HttpOnly; Path=/')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SitePreviewTest(unittest.TestCase):
    setUp = gateway.GatewayTest.setUp
    tearDown = gateway.GatewayTest.tearDown
    request = gateway.GatewayTest.request

    def service(self, stack):
        service = ThreadingHTTPServer(('127.0.0.1', 0), Website)
        service.origin = 'http://127.0.0.1:' + str(service.server_port)
        service.received = []
        run = threading.Thread(target=service.serve_forever, daemon=True)
        run.start()
        stack.callback(service.server_close)
        stack.callback(service.shutdown)
        return service

    def issue(self, url, port):
        status, _, raw = self.request('/api/site-preview/open', 'POST', {'url': url, 'port': port})
        self.assertEqual(200, status)
        return json.loads(raw)

    def local(self, host, path, method='GET', payload=None, headers=None):
        return self.request(path, method, payload, {'Host': host, **(headers or {})}, authenticated=False)

    def test_unregistered_sites_keep_their_path_and_get_scoped_authentication(self):
        with ExitStack() as stack:
            first, second = self.service(stack), self.service(stack)
            authority = 'localhost:31099'
            ticket = self.issue(first.origin + '/board/live/?a=1#loss', 31099)
            other = self.local('localhost:31100', ticket['path'], 'POST', {'ticket': ticket['ticket']})
            self.assertEqual(401, other[0])
            self.assertEqual(401, self.local(authority, '/board/live/')[0])
            status, fields, _ = self.local(authority, ticket['path'], 'POST', {'ticket': ticket['ticket']})
            self.assertEqual(303, status)
            self.assertEqual('/board/live/?a=1#loss', fields['Location'])
            self.assertIn('HttpOnly', fields['Set-Cookie'])
            self.assertEqual(401, self.local(authority, ticket['path'], 'POST', {'ticket': ticket['ticket']})[0])
            cookie = fields['Set-Cookie'].split(';', 1)[0]
            browser = {'Cookie': cookie + '; ' + self.cookie}
            status, fields, _ = self.local(authority, '/board/live/?a=1', headers=browser)
            self.assertEqual(200, status)
            self.assertNotIn('Set-Cookie', fields)
            self.assertIn("connect-src 'self' ws://" + authority, fields['Content-Security-Policy'])
            self.assertEqual(('GET', '/board/live/?a=1', first.origin.split('://')[1], None, None), first.received[0])
            self.assertEqual(403, self.local(authority, '/api/control', 'POST', b'example', headers=browser)[0])
            valid_browser = {**browser, 'Origin': 'http://' + authority, 'Sec-Fetch-Site': 'same-origin'}
            self.assertEqual((200, b'example'), self.local(authority, '/api/control', 'POST', b'example',
                                                         headers=valid_browser)[::2])
            self.assertEqual(('POST', '/api/control', first.origin.split('://')[1],
                              first.origin, 'local_website=fixture'), first.received[-1])
            first.alternate = second.origin
            self.assertEqual('/sub/route?q=4', self.local(authority, '/redirect-same', headers=browser)[1]['Location'])
            self.assertEqual(403, self.local(authority, '/redirect-away', headers=browser)[0])
            self.assertEqual([], second.received)
            self.assertEqual(200, self.request('/api/site-preview/close', 'POST', {'ticket': ticket['ticket']})[0])
            self.assertEqual(401, self.local(authority, '/api/control', headers=browser)[0])
            second_ticket = self.issue(second.origin + '/reports/', 31100)
            status, fields, _ = self.local('localhost:31100', second_ticket['path'], 'POST', {'ticket': second_ticket['ticket']})
            self.assertEqual(303, status)
            self.assertEqual(200, self.local('localhost:31100', '/reports/',
                headers={'Cookie': fields['Set-Cookie'].split(';', 1)[0]})[0])
            self.assertIsNone(second.received[-1][4])

    def test_only_authenticated_http_loopback_sites_are_allowed(self):
        route = '/api/site-preview/open'
        self.assertEqual(401, self.request(route, 'POST', {'url': 'http://localhost:4321/', 'port': 41100},
                                           headers={'Origin': self.origin}, authenticated=False)[0])
        for url in ('https://localhost:4321/', 'http://example.invalid/', 'http://192.0.2.1/',
                    'http://localhost@example.invalid/', self.origin, 'http://localhost:4321//elsewhere'):
            self.assertEqual(400, self.request(route, 'POST', {'url': url, 'port': 41100})[0], url)

    def test_browser_handoff_keeps_the_current_page_after_closing_native_preview(self):
        with ExitStack() as stack:
            service = self.service(stack)
            app = self.issue(service.origin + '/overview', 31099)
            authority, shell = 'localhost:31100', 'localhost:31101'
            current = '/board/curves?step=8#selected'
            values = {'ticket': app['ticket'], 'path': current, 'port': 31100, 'shellPort': 31101}
            self.assertEqual(401, self.request('/api/site-preview/browser', 'POST', values)[0])
            self.assertEqual(303, self.local('localhost:31099', app['path'], 'POST', {'ticket': app['ticket']})[0])
            status, _, raw = self.request('/api/site-preview/browser', 'POST', values)
            self.assertEqual(200, status)
            share = json.loads(raw)
            self.assertEqual(401, self.local(authority, share['path'])[0])
            status, fields, body = self.local(shell, share['path'])
            self.assertEqual(200, status)
            self.assertIn("frame-src http://" + authority, fields['Content-Security-Policy'])
            self.assertNotIn(current.encode(), body)
            self.assertNotIn(share['ticket'].encode(), body)
            child = {'ticket': share['ticket']}
            self.assertEqual(401, self.local(authority, app['path'], 'POST', child, {'Origin': self.origin})[0])
            status, fields, _ = self.local(authority, app['path'], 'POST', child, {'Origin': 'http://' + shell})
            self.assertEqual(303, status)
            self.assertEqual(current, fields['Location'])
            self.assertEqual(401, self.local(authority, app['path'], 'POST', child, {'Origin': 'http://' + shell})[0])
            cookie = {'Cookie': fields['Set-Cookie'].split(';', 1)[0]}
            self.assertEqual(200, self.request('/api/site-preview/close', 'POST', {'ticket': app['ticket']})[0])
            self.assertEqual(403, self.local(authority, '/board/curves',
                headers={**cookie, 'Sec-Fetch-Dest': 'document'})[0])
            status, fields, _ = self.local(authority, '/board/curves?step=8',
                headers={**cookie, 'Sec-Fetch-Dest': 'iframe', 'Sec-Fetch-Site': 'same-site'})
            self.assertEqual(200, status)
            self.assertIn("frame-ancestors 'self' http://" + shell, fields['Content-Security-Policy'])
            self.assertIn(current.encode(), self.local(shell, share['path'], headers=cookie)[2])
            self.assertEqual(401, self.local(shell, share['path'] + '?resume=1')[0])
            status, _, data = self.local(shell, share['path'] + '?resume=1',
                headers={**cookie, 'Sec-Fetch-Site': 'same-origin'})
            self.assertEqual((200, {'path': current}), (status, json.loads(data)))
            self.assertEqual(200, self.request('/api/site-preview/close', 'POST', child)[0])
            self.assertEqual(401, self.local(shell, share['path'], headers=cookie)[0])

    def test_browser_reattaches_to_a_fresh_session_for_the_same_device(self):
        with ExitStack() as stack:
            service = self.service(stack)
            app = self.issue(service.origin + '/overview', 31099)
            self.assertEqual(303, self.local('localhost:31099', app['path'], 'POST', {'ticket': app['ticket']})[0])
            details = {'ticket': app['ticket'], 'path': '/board?step=8#loss', 'port': 31100, 'shellPort': 31101}
            status, _, body = self.request('/api/site-preview/browser', 'POST', details)
            self.assertEqual(200, status)
            handoff = json.loads(body)
            content, shell = 'localhost:31100', 'localhost:31101'
            status, headers, _ = self.local(content, app['path'], 'POST', {'ticket': handoff['ticket']},
                                            {'Origin': 'http://' + shell})
            self.assertEqual(303, status)
            browser = {'Cookie': headers['Set-Cookie'].split(';')[0], 'Sec-Fetch-Site': 'same-origin'}
            state_path = handoff['path'] + '?state=1'
            check = lambda: self.local(shell, state_path, headers=browser)
            self.assertEqual(1, json.loads(check()[2])['revision'])
            device = self.state.session(self.cookie.split('=', 1)[1])['device']

            def session_fields(name):
                proof = self.state.issue_ticket(name)
                cookie = self.state.redeem(proof['ticket'], proof['instance'])
                return {'Cookie': self.state.COOKIE + '=' + cookie, 'Origin': self.origin,
                        'X-CSRF-Token': self.state.session(cookie)['csrf']}

            recovery = {'ticket': handoff['ticket'], 'recovery': handoff['recovery']}
            route = '/api/site-preview/reattach'
            self.assertEqual(401, self.request(route, 'POST', recovery, session_fields('another-device'))[0])
            self.assertEqual(200, check()[0])
            current = session_fields(device)
            self.assertEqual(401, check()[0])
            self.assertEqual(401, self.request(route, 'POST', {**recovery, 'recovery': app['ticket']}, current)[0])
            self.assertEqual(200, self.request(route, 'POST', recovery, current)[0])
            self.assertEqual(200, self.request(route, 'POST', recovery, current)[0])
            self.assertEqual({'path': '/board?step=8#loss', 'revision': 2}, json.loads(check()[2]))
            self.assertEqual(200, self.local(content, '/board?step=8', headers=browser)[0])
            self.assertEqual(200, self.request('/api/site-preview/close', 'POST', recovery, current)[0])
            self.assertEqual(401, self.request(route, 'POST', recovery, current)[0])
