"""Authenticated loopback web interface; external access goes through SSH."""
import base64
import codecs
import gzip
import hashlib
import io
from collections import deque
from contextlib import contextmanager
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import stat
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit, quote, unquote

from . import VERSION, site_preview
from .file_citations import legacy_pdf_path, native_document_paths
from .html_preview import (HTML_FRAME_PATHS, HTML_FRAME_POLICY,
                           HTML_PREVIEW_PATH, HTML_SUFFIXES, MAX_HTML_BYTES, html_document, read_html, too_large)
from .native import check_thread, valid_reference_host
from .project_files import (MAX_FILE_BYTES, TEXT_PREVIEW_BYTES, UPLOAD_DOCUMENT_BYTES, file_kind,
                            list_directory, open_entry, uploaded_document_path)
from .security import ApiError, SecureState, digest, private_directory
from .presentation import RemoteViews, turn_items, user_message_contents, visible_user_text
from .pdf_preview import PdfPreview

if os.name == 'nt':
    from .windows_files import open_local
    from .windows_state import check_state_file

def archived_work_image_path(thread, source):
    # A manually verified copy of a tool screenshot under a transient path.
    path = Path(source)
    if '\0' in source or '..' in path.parts or path.suffix.lower() != '.png':
        return None
    if os.name == 'nt':
        if not path.is_absolute() or not path.is_relative_to(Path(tempfile.gettempdir())):
            return None
    elif not source.startswith('/tmp/'):
        return None
    return f'{check_thread(thread)}/{digest(source)}.png'


MAX_CHAT_DOWNLOAD_BYTES = 5 * 1024 ** 3
RESUMABLE_DOWNLOAD_THRESHOLD = 128 * 1024 ** 2
MAX_EAGER_DOWNLOAD_CHECKSUM_BYTES = 256 * 1024 * 1024

MATH_PREFIX = 'vendor/katex-0.19.1/'
MATH_FONTS = '''AMS-Regular Caligraphic-Bold Caligraphic-Regular Fraktur-Bold
Fraktur-Regular Main-Bold Main-BoldItalic Main-Italic Main-Regular Math-BoldItalic
Math-Italic SansSerif-Bold SansSerif-Italic SansSerif-Regular Script-Regular
Size1-Regular Size2-Regular Size3-Regular Size4-Regular Typewriter-Regular'''.split()
MATH_ASSETS = frozenset([MATH_PREFIX + name for name in ('katex.min.js', 'katex.min.css', 'LICENSE', 'NOTICE.json')]
    + [MATH_PREFIX + 'fonts/KaTeX_' + name + '.woff2' for name in MATH_FONTS])
FLOW_PREFIX = 'vendor/mermaid-flow-1.1.3/'
FLOW_ENGINE = FLOW_PREFIX + 'flowchart.min.js'
FLOW_ASSETS = {FLOW_ENGINE} | {
    FLOW_PREFIX + name for name in ('LICENSE.beautiful-mermaid', 'LICENSE.elkjs', 'NOTICE.json')}
APP_ASSETS = {'app.css', 'app.js', 'workspace.css', 'workspace.js', 'math.js', 'login.js', 'icon.svg',
              'flowchart.js', 'flowchart-worker.js'}
STATIC_ASSETS = APP_ASSETS | MATH_ASSETS | FLOW_ASSETS


def reparse_point(info):
    return bool(os.name == 'nt' and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def regular_upload(info):
    return (stat.S_ISREG(info.st_mode) and not reparse_point(info)
            and (os.name == 'nt' or info.st_uid == os.getuid()))


@contextmanager
def new_upload(path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= os.O_BINARY if os.name == 'nt' else os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            yield stream
    except BaseException:
        path.unlink(missing_ok=True)
        raise


class EventStream:
    def __init__(self):
        self.cv = threading.Condition()
        self.sequence = 0
        self.events = deque(maxlen=1024)
        self.streams = {}

    def publish(self, kind, thread_id=None):
        with self.cv:
            self.sequence += 1
            self.events.append((self.sequence, {'type': kind, 'threadId': thread_id}))
            self.cv.notify_all()

    def wait(self, after, timeout=15):
        with self.cv:
            if self.sequence <= after:
                self.cv.wait(timeout)
            if self.events and after and after < self.events[0][0] - 1:
                return [(self.sequence, {'type': 'reset', 'threadId': None})]
            return [event for event in self.events if event[0] > after]


class WebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 24

    def __init__(self, address, state, engine, web_root, read_only=False):
        if address[0] != '127.0.0.1':
            raise ValueError('Codex Link only listens on IPv4 loopback')
        self.state, self.engine = state, engine
        self.read_only = read_only
        self.web_root = Path(web_root).resolve()
        self.events = EventStream()
        self.views = RemoteViews(engine, state.instance)
        self.slots = threading.BoundedSemaphore(32)
        self.uploads = private_directory(state.directory / 'uploads')
        self.documents = private_directory(self.uploads / 'documents')
        self.work_images = private_directory(state.directory / 'work-images')
        self.downloads = Path.home().resolve() / 'Downloads'
        self.upload_lock = threading.Lock()
        self.document_slots = threading.BoundedSemaphore(2)
        self.preview_slots = threading.BoundedSemaphore(2)
        self.pdf = PdfPreview()
        self.download_hash_slot = threading.BoundedSemaphore(1)
        super().__init__(address, Handler)
        self.site_previews = site_preview.SitePreviews(state, self.server_port)
        self.engine.on_change = self.events.publish

    def queue_download_checksum(self, stream, info):
        # A resumed transfer can finish without having streamed the prefix on this connection.
        if not self.download_hash_slot.acquire(blocking=False):
            return
        try:
            fd = os.dup(stream.fileno())
        except OSError:
            self.download_hash_slot.release()
            raise

        def calculate():
            try:
                with os.fdopen(fd, 'rb') as original:
                    self.pdf.checksum(original, info)
            except (OSError, ApiError):
                pass
            finally:
                self.download_hash_slot.release()

        try:
            threading.Thread(target=calculate, name='codex-link-download-checksum', daemon=True).start()
        except Exception:
            os.close(fd)
            self.download_hash_slot.release()
            raise

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'CodexLink'
    sys_version = ''

    def log_message(self, *args):
        # Request URLs, credentials and conversation contents are never logged.
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def headers_for_response(self, content_type, length=None, cache=False, html_frame=False):
        self.send_header('Content-Type', content_type)
        if length is not None:
            self.send_header('Content-Length', str(length))
        self.send_header('Cache-Control', 'public, max-age=300' if cache else 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        self.send_header('X-Frame-Options', 'SAMEORIGIN' if html_frame else 'DENY')
        self.send_header('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        if html_frame:
            policy = HTML_FRAME_POLICY
            self.send_header('X-Codex-Link-Preview', 'isolated-html-v1')
            self.send_header('X-DNS-Prefetch-Control', 'off')
        else:
            policy = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                      "img-src 'self' data: blob:; connect-src 'self'; font-src 'self'; "
                      "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            if content_type.startswith('text/html'):
                origin = self.validate_host()
                policy += '; frame-src ' + ' '.join(origin + path for path in HTML_FRAME_PATHS)
        self.send_header('Content-Security-Policy', policy)

    def json_reply(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
        compressed = (self.path.startswith(('/api/view/', '/api/thread/'))
                      and len(body) > 1024 and 'gzip' in self.headers.get('Accept-Encoding', ''))
        if compressed:
            body = gzip.compress(body, compresslevel=4)
        self.send_response(status)
        self.headers_for_response('application/json; charset=utf-8', len(body))
        if compressed:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def validate_host(self):
        values = self.headers.get_all('Host') or []
        if len(values) != 1 or not re.fullmatch(r'127\.0\.0\.1:[0-9]{1,5}', values[0]):
            raise ApiError('invalid_host', '连接地址无效', 403)
        if not 1 <= int(values[0].split(':')[1]) <= 65535:
            raise ApiError('invalid_host', '连接地址无效', 403)
        return 'http://' + values[0]

    def cookie(self):
        try:
            cookies = SimpleCookie(self.headers.get('Cookie', ''))
            return cookies[self.server.state.COOKIE].value if self.server.state.COOKIE in cookies else ''
        except Exception:
            return ''

    def authenticated(self, mutation=False):
        expected = self.validate_host()
        origin = self.headers.get('Origin')
        if origin and origin != expected:
            raise ApiError('invalid_origin', '请求来源校验失败', 403)
        cookie = self.cookie()
        if mutation:
            if origin != expected:
                raise ApiError('invalid_origin', '请求来源校验失败', 403)
            return self.server.state.check_csrf(cookie, self.headers.get('X-CSRF-Token'))
        return self.server.state.session(cookie)

    def body_length(self, limit):
        values = self.headers.get_all('Content-Length') or []
        if self.headers.get('Transfer-Encoding') or len(values) != 1 or not values[0].isdigit():
            self.close_connection = True
            raise ApiError('invalid_body', '请求格式无效', 400)
        size = int(values[0])
        if size > limit:
            self.close_connection = True
            raise ApiError('body_too_large', '内容超过大小限制', 413)
        return size

    def read_body(self, limit=524288):
        size = self.body_length(limit)
        data = self.rfile.read(size)
        if len(data) != size:
            raise ApiError('incomplete_body', '请求传输未完成', 400)
        return data

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        authority = site_preview.browser_host(self)
        if authority:
            return site_preview.proxy(self, authority)
        try:
            self.validate_host()
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == '/health':
                if self.headers.get('Origin'):
                    raise ApiError('invalid_origin', '请求来源校验失败', 403)
                return self.json_reply({'protocol': 2, 'instance': self.server.state.instance, 'version': VERSION})
            if path[1:] in STATIC_ASSETS:
                return self.static_file(path[1:])
            if path == '/':
                try:
                    self.authenticated()
                    return self.static_file('index.html')
                except ApiError as error:
                    if error.status != 401:
                        raise
                    return self.static_file('login.html')
            self.authenticated()
            query = parse_qs(parsed.query, keep_blank_values=True)
            if self.server.read_only and path in ('/api/files', '/api/file-text', '/api/media', '/api/pdf', '/api/pdf/page', HTML_PREVIEW_PATH):
                raise ApiError('pilot_read_only', 'Windows 试点只开放会话阅读', 403)
            if path == '/api/session':
                session = self.server.state.session(self.cookie())
                return self.json_reply(dict(session, host=self.server.engine.host_info(), version=VERSION,
                                            readOnly=self.server.read_only))
            if path == '/api/status':
                return self.json_reply(self.server.engine.status())
            if path == '/api/threads':
                return self.json_reply(self.server.engine.threads(query.get('cursor', [None])[0]))
            if path == '/api/thread-search':
                return self.search_threads(query)
            if path == '/api/projects':
                return self.json_reply(self.server.engine.projects())
            if path == '/api/usage':
                return self.json_reply(self.server.engine.usage(refresh=query.get('refresh') == ['1']))
            if path == '/api/files':
                return self.project_files(query)
            if path == '/api/file-text':
                return self.project_text(query)
            match = re.fullmatch(r'/api/action/([A-Za-z0-9_-]{16,80})', path)
            if match:
                return self.json_reply(self.server.state.action_status(match.group(1)))
            match = re.fullmatch(r'/api/thread/([0-9a-fA-F-]{36})', path)
            if match:
                view = self.server.views.page(match.group(1))
                return self.json_reply(dict(view['header'], turns=view['turns'], revision=view['revision']))
            match = re.fullmatch(r'/api/view/([0-9a-fA-F-]{36})(/detail)?', path)
            if match:
                if match.group(2):
                    return self.json_reply(self.server.views.detail(match.group(1), query.get('cursor', [''])[0]))
                return self.json_reply(self.server.views.page(match.group(1),
                    since=query.get('since', [None])[0], cursor=query.get('cursor', [None])[0]))
            if path == '/api/events':
                return self.event_stream(query)
            if path == '/api/media':
                return self.media(query)
            if path in ('/api/pdf', '/api/pdf/page'):
                return self.pdf(query, page=path.endswith('/page'))
            if path == HTML_PREVIEW_PATH:
                return self.html_preview(query)
            raise ApiError('not_found', '页面不存在', 404)
        except ApiError as error:
            self.json_reply(error.json(), error.status)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception:
            self.json_reply({'error': 'unavailable', 'message': '电脑端暂时不可用，请稍后重试'}, 503)

    def do_POST(self):
        authority = site_preview.browser_host(self)
        if authority:
            return site_preview.proxy(self, authority)
        try:
            expected = self.validate_host()
            path = urlsplit(self.path).path
            if path == '/api/open':
                origin = self.headers.get('Origin')
                if origin and origin not in (expected, 'null'):
                    raise ApiError('invalid_origin', '请求来源校验失败', 403)
                body = self.read_body(4096)
                content_type = self.headers.get('Content-Type', '').split(';')[0]
                if content_type == 'application/json':
                    payload = json.loads(body)
                elif content_type == 'application/x-www-form-urlencoded':
                    form = parse_qs(body.decode('utf-8'), strict_parsing=True)
                    payload = {key: value[0] for key, value in form.items()}
                else:
                    raise ApiError('invalid_body', '连接校验格式无效', 415)
                cookie = self.server.state.redeem(payload.get('ticket'), payload.get('instance'))
                self.send_response(303)
                self.headers_for_response('text/plain; charset=utf-8', 0)
                self.send_header('Set-Cookie', self.server.state.COOKIE + '=' + cookie + '; Path=/; HttpOnly; SameSite=Strict')
                self.send_header('Location', '/')
                self.end_headers()
                return
            self.authenticated(mutation=True)
            if path == '/api/logout':
                self.read_body(4096)
                self.server.state.revoke(self.cookie())
                return self.json_reply({'ok': True})
            if self.server.read_only:
                raise ApiError('pilot_read_only', 'Windows 试点只开放会话阅读', 403)
            if path in ('/api/site-preview/open', '/api/site-preview/browser', '/api/site-preview/reattach',
                        '/api/site-preview/close'):
                payload = json.loads(self.read_body(8192))
                if path.endswith('/open'):
                    return self.json_reply(self.server.site_previews.issue(payload, self.cookie()))
                if path.endswith('/browser'):
                    return self.json_reply(self.server.site_previews.handoff(payload, self.cookie()))
                if path.endswith('/reattach'):
                    return self.json_reply(self.server.site_previews.reattach(payload, self.cookie()))
                self.server.site_previews.close(payload, self.cookie())
                return self.json_reply({'ok': True})
            if path == '/api/upload':
                return self.upload(json.loads(self.read_body(12 * 1024 * 1024)))
            if path == '/api/upload-file':
                return self.upload_file()
            if path != '/api/action':
                raise ApiError('not_found', '页面不存在', 404)
            payload = json.loads(self.read_body())
            if not isinstance(payload, dict):
                raise ApiError('invalid_body', '操作格式无效')
            identity = payload.pop('actionId', None)
            cached = self.server.state.lookup_action(identity, payload)
            if cached is not None:
                return self.json_reply(cached['data'], cached['httpStatus'])
            if payload.get('kind') == 'answer':
                self.server.views.check_approval(payload.get('threadId'), payload)
            # Validate before claiming an action, so rejected stale UI can refresh.
            prepared = self.server.engine.prepare_action(payload, identity, self.server.uploads)
            cached = self.server.state.claim_action(identity, payload)
            if cached is not None:
                return self.json_reply(cached['data'], cached['httpStatus'])
            try:
                result = self.server.engine.execute_action(prepared)
            except ApiError as error:
                if error.code in ('delivery_uncertain', 'native_disconnected', 'native_response_changed', 'native_rejected'):
                    self.server.state.uncertain_action(identity)
                else:
                    # The native response confirmed rejection; cache that result too.
                    result = dict(error.json(), rejected=True)
                    self.server.state.finish_action(identity, {'httpStatus': error.status, 'data': result})
                raise
            except Exception:
                self.server.state.uncertain_action(identity)
                raise ApiError('delivery_uncertain', '投递结果尚未确认，请先检查会话状态', 503)
            self.server.state.finish_action(identity, {'httpStatus': 200, 'data': result})
            return self.json_reply(result)
        except ApiError as error:
            self.close_connection = True
            self.json_reply(error.json(), error.status)
        except (ValueError, UnicodeError, TypeError, KeyError):
            self.close_connection = True
            self.json_reply({'error': 'invalid_body', 'message': '请求格式无效'}, 400)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception:
            self.close_connection = True
            self.json_reply({'error': 'unavailable', 'message': '电脑端暂时不可用，请稍后重试'}, 503)

    def do_OPTIONS(self):
        # There is no cross-origin API access.
        self.json_reply({'error': 'cross_origin_not_allowed'}, 403)

    def preview_write(self):
        authority = site_preview.browser_host(self)
        if authority:
            return site_preview.proxy(self, authority)
        self.close_connection = True
        self.json_reply({'error': 'method_not_allowed'}, 405)

    do_PUT = do_PATCH = do_DELETE = preview_write

    def static_file(self, name):
        if name not in STATIC_ASSETS and name not in ('index.html', 'login.html'):
            raise ApiError('not_found', '页面不存在', 404)
        path = self.server.web_root / name
        data = path.read_bytes()
        kind = 'font/woff2' if name.endswith('.woff2') else mimetypes.guess_type(name)[0] or 'application/octet-stream'
        compressed = name == FLOW_ENGINE and any(
            value.strip().lower() == 'gzip' for value in self.headers.get('Accept-Encoding', '').split(','))
        if compressed:
            data = gzip.compress(data, compresslevel=4, mtime=0)
        self.send_response(200)
        self.headers_for_response(kind + ('; charset=utf-8' if kind.startswith('text/') or name.endswith('.js') else ''),
                                  len(data), cache=name in MATH_ASSETS or name in FLOW_ASSETS)
        if name == FLOW_ENGINE:
            self.send_header('Vary', 'Accept-Encoding')
        if compressed:
            self.send_header('Content-Encoding', 'gzip')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def event_stream(self, query):
        session_key = self.cookie()
        events = self.server.events
        with events.cv:
            count = events.streams.get(session_key, 0)
            if count >= 2:
                raise ApiError('too_many_streams', '此设备已有连接，请关闭多余页面', 429)
            events.streams[session_key] = count + 1
        try:
            try:
                after = int(self.headers.get('Last-Event-ID') or query.get('after', ['0'])[0])
            except ValueError:
                after = 0
            self.send_response(200)
            self.headers_for_response('text/event-stream; charset=utf-8')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b'retry: 1500\n\n')
            self.wfile.flush()
            deadline = time.monotonic() + 55
            while time.monotonic() < deadline:
                self.server.state.session(session_key)
                batch = events.wait(after, timeout=10)
                if not batch:
                    self.wfile.write(b': keepalive\n\n')
                for identity, event in batch:
                    self.wfile.write(('id: ' + str(identity) + '\ndata: ' + json.dumps(event, ensure_ascii=False) + '\n\n').encode())
                    after = identity
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, socket.timeout, ApiError):
            pass
        finally:
            with events.cv:
                count = events.streams.get(session_key, 1) - 1
                if count:
                    events.streams[session_key] = count
                else:
                    events.streams.pop(session_key, None)

    def upload(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get('data'), str):
            raise ApiError('invalid_upload', '图片格式无效')
        try:
            data = base64.b64decode(payload['data'], validate=True)
        except ValueError:
            raise ApiError('invalid_upload', '图片数据无效')
        if not 0 < len(data) <= 8 * 1024 * 1024:
            raise ApiError('upload_too_large', '每张图片最多 8 MB', 413)
        extension = ('png' if data.startswith(b'\x89PNG\r\n\x1a\n') else
                     'jpg' if data.startswith(b'\xff\xd8\xff') else
                     'webp' if data.startswith(b'RIFF') and data[8:12] == b'WEBP' else None)
        if extension is None:
            raise ApiError('invalid_upload', '支持 PNG、JPEG 和 WebP 图片')
        identity = secrets.token_hex(16) + '.' + extension
        path = self.server.uploads / identity
        with self.server.upload_lock:
            total, count = 0, 0
            for item in self.server.uploads.iterdir():
                info = item.lstat()
                if not regular_upload(info):
                    continue
                total += info.st_size
                count += 1
            if count >= 200 or total + len(data) > 128 * 1024 * 1024:
                raise ApiError('upload_quota', '图片缓存已满，请稍后再试或在电脑端整理', 413)
            with new_upload(path) as stream:
                stream.write(data)
        return self.json_reply({'id': identity, 'name': str(payload.get('name', '图片'))[:120],
                                'url': '/api/media?upload=' + identity})

    def upload_file(self):
        if self.headers.get_content_type() != 'application/octet-stream':
            raise ApiError('invalid_upload', '附件传输格式无效', 415)
        length = self.body_length(UPLOAD_DOCUMENT_BYTES)
        name = unquote(self.headers.get('X-File-Name', ''), errors='strict')
        identity = secrets.token_hex(16)
        uploaded_document_path(identity, name)
        if not self.server.document_slots.acquire(blocking=False):
            raise ApiError('upload_busy', '电脑正在接收其他附件，请稍后重试', 503)
        root = self.server.documents
        try:
            with tempfile.TemporaryDirectory(prefix='.partial-', dir=root) as staging:
                staging = private_directory(Path(staging))
                with new_upload(staging / name) as stream:
                    remaining = length
                    while remaining:
                        data = self.rfile.read(min(65536, remaining))
                        if not data:
                            raise ApiError('incomplete_body', '附件传输未完成，请重新拖入', 400)
                        stream.write(data)
                        remaining -= len(data)
                with self.server.upload_lock:
                    total, count = 0, 0
                    for directory in root.iterdir():
                        if not re.fullmatch(r'[a-f0-9]{32}', directory.name):
                            continue
                        info = directory.lstat()
                        if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
                            continue
                        for file in directory.iterdir():
                            info = file.lstat()
                            if regular_upload(info):
                                total += info.st_size
                                count += 1
                    if count >= 200 or total + length > MAX_FILE_BYTES:
                        raise ApiError('upload_quota', '电脑端附件缓存已满', 413)
                    os.rename(staging, root / identity)
        finally:
            self.server.document_slots.release()
        return self.json_reply({'id': identity, 'name': name, 'size': length})

    def search_threads(self, query):
        term = query.get('q', [''])[0].strip()
        mentions = query.get('scope') == ['mentions']
        if mentions and 'hostId' not in query and not term and 'cursor' not in query:
            return self.json_reply(self.server.engine.mention_catalog())
        host = query.get('hostId', ['local'])[0] if mentions else 'local'
        if not valid_reference_host(host):
            raise ApiError('bad_reference_host', '引用的会话主机标识无效')
        if not 1 <= len(term) <= 160:
            raise ApiError('bad_search', '请输入 1 到 160 个字符搜索会话')
        native_cursor, offset = None, 0
        if query.get('cursor', [''])[0]:
            position = self.server.views.untoken(query['cursor'][0], 'catalog', 'search')
            if position['query'] != term or position.get('host', 'local') != host:
                raise ApiError('bad_cursor', '搜索条件已变化，请重新搜索')
            native_cursor, offset = position['cursor'], position['offset']
        if host == 'local':
            found, following = self.server.engine.search_threads(term, native_cursor, offset)
        else:
            found, following = self.server.engine.search_threads(term, native_cursor, offset, host=host)
        next_token = (self.server.views.token('catalog', 'search', query=term, host=host,
                                             cursor=following[0], offset=following[1])
                      if following else None)
        return self.json_reply({'threads': found, 'nextCursor': next_token})

    def project_files(self, query):
        thread = check_thread(query.get('thread', [''])[0])
        directory = query.get('directory', [''])[0]
        root = self.server.engine.project_root(thread)
        after = None
        if query.get('cursor', [''])[0]:
            position = self.server.views.untoken(query['cursor'][0], thread, 'directory')
            if position['path'] != directory or position['root'] != str(root):
                raise ApiError('bad_cursor', '目录已变化，请重新打开')
            after = tuple(position['after'])
        entries, following = list_directory(root, directory, after)
        next_token = (self.server.views.token(thread, 'directory', path=directory, root=str(root), after=following)
                      if following else None)
        return self.json_reply({'root': root.name, 'directory': directory, 'entries': entries, 'nextCursor': next_token})

    def project_text(self, query):
        with self.open_project_media(query) as (stream, path, _):
            if file_kind(path.name) != 'text':
                raise ApiError('preview_unavailable', '此文件请下载后查看', 415)
            data = stream.read(TEXT_PREVIEW_BYTES + 1)
            truncated = len(data) > TEXT_PREVIEW_BYTES
            try:
                value = codecs.getincrementaldecoder('utf-8')().decode(data[:TEXT_PREVIEW_BYTES], final=not truncated)
                if '\0' in value:
                    raise ValueError()
            except (UnicodeError, ValueError):
                raise ApiError('preview_unavailable', '此文件无法作为 UTF-8 文本预览', 415)
        return self.json_reply({'text': value, 'truncated': truncated})

    @contextmanager
    def open_project_media(self, query):
        thread = check_thread(query.get('thread', [''])[0])
        relative = query.get('path', [''])[0]
        root = self.server.engine.project_root(thread)
        with open_entry(root, relative) as (descriptor, path, info):
            with os.fdopen(descriptor, 'rb', closefd=False) as stream:
                yield stream, path, info

    @contextmanager
    def open_document(self, path, turns):
        if path.parent.parent != self.server.documents:
            raise ApiError('file_denied', '附件路径无效', 403)
        relative = uploaded_document_path(path.parent.name, path.name)
        for turn in turns:
            for item in turn_items(turn):
                if not isinstance(item, dict) or item.get('type') not in ('userMessage', 'steeringUserMessage'):
                    continue
                for content in user_message_contents(item):
                    if not isinstance(content, dict) or content.get('type') not in ('text', 'input_text'):
                        continue
                    text = content.get('text')
                    if isinstance(text, dict):
                        text = text.get('text')
                    if not isinstance(text, str):
                        continue
                    _, files = visible_user_text(text)
                    if any(file.get('path') == str(path) for file in files):
                        with open_entry(self.server.documents, relative) as (descriptor, checked, info):
                            with os.fdopen(descriptor, 'rb', closefd=False) as stream:
                                yield stream, checked, info
                        return
        raise ApiError('file_denied', '当前会话未引用此附件', 403)

    def attached_download(self, requested, turns):
        candidates = {Path(value) for value in (requested, legacy_pdf_path(requested))}
        candidates = {path for path in candidates if (path.is_absolute()
                      and path.is_relative_to(self.server.downloads)
                      and path.suffix.lower() in ('.pdf', '.html', '.htm'))}
        if not candidates:
            return None
        for turn in turns:
            for item in turn_items(turn):
                if not isinstance(item, dict) or item.get('type') not in ('userMessage', 'steeringUserMessage'):
                    continue
                for content in user_message_contents(item):
                    if not isinstance(content, dict) or content.get('type') not in ('text', 'input_text'):
                        continue
                    value = content.get('text')
                    if isinstance(value, dict):
                        value = value.get('text')
                    for path in native_document_paths(value):
                        if Path(path) in candidates:
                            return Path(path)
        return None

    @contextmanager
    def open_media(self, query, max_bytes=MAX_FILE_BYTES):
        if query.get('project') == ['1']:
            with self.open_project_media(query) as file:
                yield file
            return
        exact_files = []
        upload = query.get('upload', [None])[0]
        if upload:
            if not re.fullmatch(r'[0-9a-f]{32}\.(png|jpg|webp)', upload):
                raise ApiError('invalid_file', '图片不存在', 404)
            path = self.server.uploads / upload
            roots = [self.server.uploads]
        else:
            thread_id = query.get('thread', [''])[0]
            requested = query.get('path', [''])[0]
            if os.name == 'nt' and re.match(r'^/[a-zA-Z]:/', requested):
                # The URL pathname of file:///C:/... has one extra leading slash.
                requested = requested[1:]
            if hasattr(self.server.engine, 'remote_state'):
                source = self.server.engine.remote_state(thread_id)
                raw = source['state']
                snapshot = {'cwd': raw.get('cwd') or self.server.engine.catalog.get(thread_id, {}).get('cwd'),
                            'turns': self.server.engine._turns(raw)}
            else:
                snapshot = self.server.engine.snapshot(thread_id)
            path = Path(requested)
            archived = archived_work_image_path(thread_id, requested)
            if archived and (self.server.work_images / archived).is_file():
                referenced = any(isinstance(item, dict) and item.get('type') == 'imageView'
                                 and (item.get('path') or item.get('filePath')) == requested
                                 for turn in snapshot.get('turns', []) for item in turn_items(turn))
                if not referenced:
                    raise ApiError('file_denied', '当前会话没有此工作截图', 403)
                with open_entry(self.server.work_images, archived) as (descriptor, checked, info):
                    if os.name == 'nt':
                        try:
                            check_state_file(checked, private=True)
                        except (OSError, RuntimeError) as error:
                            raise ApiError('file_denied', '工作截图权限异常', 403) from error
                    elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                        raise ApiError('file_denied', '工作截图权限异常', 403)
                    if info.st_size > 8 * 1024 * 1024:
                        raise ApiError('file_too_large', '工作截图过大，请在电脑端打开', 413)
                    with os.fdopen(descriptor, 'rb', closefd=False) as stream:
                        if stream.read(8) != b'\x89PNG\r\n\x1a\n':
                            raise ApiError('preview_unavailable', '工作截图格式无效', 422)
                        stream.seek(0)
                        yield stream, path, info
                return
            if path.is_relative_to(self.server.documents):
                with self.open_document(path, snapshot.get('turns', [])) as file:
                    yield file
                return
            attached = self.attached_download(requested, snapshot.get('turns', []))
            if attached is not None:
                relative = attached.relative_to(self.server.downloads).as_posix()
                with open_entry(self.server.downloads, relative) as (descriptor, checked, info):
                    if info.st_size > max_bytes:
                        raise ApiError('file_too_large', '文件过大，请在电脑端打开', 413)
                    with os.fdopen(descriptor, 'rb', closefd=False) as stream:
                        yield stream, checked, info
                return
            roots = self.server.engine.file_roots(snapshot)
            for turn in snapshot.get('turns', []):
                for item in turn_items(turn):
                    if not isinstance(item, dict) or item.get('type') not in ('userMessage', 'steeringUserMessage'):
                        continue
                    for content in user_message_contents(item):
                        if (isinstance(content, dict) and content.get('type') == 'localImage'
                                and isinstance(content.get('path'), str)):
                            candidate = Path(content['path'])
                            if candidate.is_absolute() and '\0' not in str(candidate):
                                exact_files.append(candidate if os.name == 'nt' else candidate.resolve())
            if not path.is_absolute():
                cwd = snapshot.get('cwd')
                if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                    raise ApiError('file_denied', '当前会话没有可用文件目录', 403)
                path = Path(cwd) / path
        if os.name == 'nt':
            if path not in exact_files and not any(root in path.parents for root in roots):
                raise ApiError('file_denied', '文件不在当前会话的读取范围内', 403)
            with open_local(path) as (descriptor, checked, info):
                if info.st_size > max_bytes:
                    raise ApiError('file_too_large', '文件过大，请在电脑端打开', 413)
                with os.fdopen(descriptor, 'rb', closefd=False) as stream:
                    yield stream, checked, info
            return
        try:
            path = path.resolve(strict=True)
            allowed = [Path(root).resolve(strict=True) for root in roots]
            if path not in exact_files and not any(path == root or root in path.parents for root in allowed):
                raise ApiError('file_denied', '文件不在当前会话的读取范围内', 403)
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as stream:
                info = os.fstat(stream.fileno())
                actual = Path(os.readlink('/proc/self/fd/' + str(stream.fileno()))).resolve(strict=True)
                if (not stat.S_ISREG(info.st_mode) or actual != path
                        or actual not in exact_files and not any(actual == root or root in actual.parents for root in allowed)):
                    raise ApiError('file_denied', '文件身份发生变化，请重新打开', 403)
                if info.st_size > max_bytes:
                    raise ApiError('file_too_large', '文件过大，请在电脑端打开', 413)
                yield stream, path, info
        except (FileNotFoundError, PermissionError, ValueError):
            raise ApiError('file_not_found', '文件不存在或当前账号无法读取', 404)

    def pdf(self, query, page=False):
        with self.open_media(query) as (stream, path, info):
            if not page:
                return self.json_reply(self.server.pdf.info(stream, info, path.name[:200]))
            value = query.get('page', [''])[0]
            if not re.fullmatch(r'[0-9]{1,6}', value):
                raise ApiError('bad_pdf_page', '请输入有效PDF页码', 416)
            content = self.server.pdf.page(stream, info, int(value), query.get('version', [''])[0])
            self.send_response(200)
            self.headers_for_response('image/jpeg', len(content))
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(content)

    def html_preview(self, query):
        if self.command == 'GET' and (self.headers.get_all('Sec-Fetch-Dest') not in (None, ['iframe'])
                                     or self.headers.get_all('Sec-Fetch-Site') not in (None, ['same-origin'])):
            raise ApiError('html_preview_frame', '请从会话内打开 HTML 预览。', 403)
        if not self.server.preview_slots.acquire(timeout=2):
            raise ApiError('preview_busy', '文件预览准备中，请稍后重试。', 503)
        try:
            with self.open_media(query, max_bytes=MAX_HTML_BYTES) as (stream, path, info):
                if path.suffix.lower() not in HTML_SUFFIXES:
                    raise ApiError('html_format', '请选择 HTML 文件。', 415)
                if info.st_size > MAX_HTML_BYTES:
                    raise too_large()
                source = read_html(stream)
                # An attachment grants the file itself. Project pages may include neighboring assets.
                directory = None if (path.is_relative_to(self.server.downloads)
                                     or path.is_relative_to(self.server.documents)) else path.parent
                content = html_document(source, directory)
            self.send_response(200)
            self.headers_for_response('text/html; charset=utf-8', len(content), html_frame=True)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(content)
        finally:
            self.server.preview_slots.release()

    def media(self, query):
        thumbnail_request = query.get('preview') == ['1']
        limit = MAX_FILE_BYTES if thumbnail_request else MAX_CHAT_DOWNLOAD_BYTES
        with self.open_media(query, max_bytes=limit) as (stream, path, info):
            mime = ('application/octet-stream' if path.suffix.lower() in HTML_SUFFIXES
                    else mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
            inline = mime in ('image/png', 'image/jpeg', 'image/webp', 'image/gif')
            if thumbnail_request:
                if not inline:
                    raise ApiError('preview_unavailable', '此文件没有图片预览', 415)
                if not self.server.preview_slots.acquire(timeout=2):
                    raise ApiError('preview_busy', '图片预览准备中，请稍后重试', 503)
                try:
                    try:
                        from PIL import Image
                    except ImportError:
                        raise ApiError('preview_unavailable', '电脑未安装图片预览组件，可点按读取原图', 503)
                    with Image.open(stream) as original:
                        if original.width * original.height > 40000000:
                            raise ApiError('preview_too_large', '图片像素过大，可点按读取原图', 413)
                        original.draft('RGB', (512, 512))
                        original.thumbnail((512, 512))
                        converted = original.convert('RGB')
                        output = io.BytesIO()
                        converted.save(output, format='JPEG', quality=70, optimize=True)
                        thumbnail = output.getvalue()
                        if len(thumbnail) > 65536:
                            converted.thumbnail((384, 384))
                            output = io.BytesIO()
                            converted.save(output, format='JPEG', quality=50, optimize=True)
                            thumbnail = output.getvalue()
                        if len(thumbnail) > 65536:
                            raise ApiError('preview_too_large', '预览内容过大，可点按读取原图', 413)
                    self.send_response(200)
                    self.headers_for_response('image/jpeg', len(thumbnail))
                    self.end_headers()
                    if self.command != 'HEAD':
                        self.wfile.write(thumbnail)
                    return
                except (OSError, ValueError):
                    raise ApiError('preview_unavailable', '图片暂时无法预览，可点按读取原图', 422)
                finally:
                    self.server.preview_slots.release()
            identity = PdfPreview.identity(info)
            etag = '"' + identity + '"'
            resume = query.get('resume') == ['1'] and info.st_size > RESUMABLE_DOWNLOAD_THRESHOLD
            verify = query.get('checksum') == ['1']
            requested_range = self.headers.get('Range')
            if resume:
                match_tag = self.headers.get('If-Match')
                if match_tag not in (None, etag) or self.headers.get('If-Range') not in (None, etag):
                    raise ApiError('file_changed', '电脑上的原文件已变化', 412)
                if (self.command == 'GET' or verify) and match_tag != etag:
                    raise ApiError('file_identity_required', '请核对原文件后再继续下载', 428)
                if self.command == 'GET' and not requested_range:
                    raise ApiError('bad_download_range', '大文件下载需要有效的字节范围', 400)
            if verify:
                if not resume or self.command != 'HEAD' or requested_range:
                    raise ApiError('invalid_download_checksum', '文件校验请求无效', 400)
                checksum = self.server.pdf.cached_checksum(identity)
                if checksum is None:
                    self.server.queue_download_checksum(stream, info)
                self.send_response(200 if checksum else 202)
                self.headers_for_response('application/octet-stream', 0)
                self.send_header('ETag', etag)
                if checksum:
                    self.send_header('X-Content-SHA256', checksum)
                self.end_headers()
                return
            start, end = 0, info.st_size - 1
            if self.headers.get('If-Range') not in (None, etag):
                requested_range = None
            if requested_range:
                match = re.fullmatch(r'bytes=([0-9]{0,20})-([0-9]{0,20})', requested_range)
                try:
                    if not match or not (match[1] or match[2]) or not info.st_size:
                        raise ValueError()
                    if not match[1]:
                        count = int(match[2])
                        if count <= 0:
                            raise ValueError()
                        start = max(0, info.st_size - count)
                    else:
                        start = int(match[1])
                        end = min(int(match[2]), end) if match[2] else end
                    if start > end or start >= info.st_size:
                        raise ValueError()
                except ValueError:
                    self.send_response(416)
                    self.headers_for_response('application/octet-stream', 0)
                    self.send_header('Content-Range', 'bytes */' + str(info.st_size))
                    self.end_headers()
                    return
            if query.get('download') == ['1'] or resume:
                inline = False
            large_file = info.st_size > MAX_EAGER_DOWNLOAD_CHECKSUM_BYTES
            if inline and large_file:
                raise ApiError('file_too_large', '图片过大，请下载原文件', 413)
            length = max(0, end - start + 1)
            checksum = None
            streamed_digest = None
            if resume:
                checksum = self.server.pdf.cached_checksum(identity)
                if checksum is None and self.command == 'GET' and length == info.st_size:
                    streamed_digest = hashlib.sha256()
            elif not inline and not requested_range:
                if large_file:
                    checksum = self.server.pdf.cached_checksum(identity)
                    if checksum is None and self.command != 'HEAD':
                        streamed_digest = hashlib.sha256()
                elif mime == 'application/pdf' or self.command != 'HEAD':
                    checksum = self.server.pdf.checksum(stream, info)
            self.send_response(206 if requested_range else 200)
            self.headers_for_response(mime if inline or mime == 'application/pdf' else 'application/octet-stream', length)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('ETag', etag)
            if resume:
                self.send_header('X-Codex-Link-Resumable', '1')
            if checksum:
                self.send_header('X-Content-SHA256', checksum)
            elif streamed_digest is not None:
                self.send_header('X-Content-SHA256-Pending', '1')
            if requested_range:
                self.send_header('Content-Range', 'bytes %s-%s/%s' % (start, end, info.st_size))
            if not inline:
                fallback = 'download.pdf' if mime == 'application/pdf' else 'download'
                self.send_header('Content-Disposition', 'attachment; filename="' + fallback + '"; filename*=UTF-8\'\'' + quote(path.name, safe=''))
            self.end_headers()
            if self.command != 'HEAD':
                stream.seek(start)
                remaining = length
                while remaining:
                    part = stream.read(min(65536, remaining))
                    if not part:
                        self.close_connection = True
                        break
                    remaining -= len(part)
                    if streamed_digest is not None:
                        streamed_digest.update(part)
                    if (large_file or resume) and not remaining:
                        if PdfPreview.identity(os.fstat(stream.fileno())) != identity:
                            self.close_connection = True
                            break
                        # Publish before the final chunk so the client's HEAD can find it.
                        if streamed_digest is not None:
                            self.server.pdf.remember_checksum(identity, streamed_digest.hexdigest())
                    self.wfile.write(part)

class ControlServer(getattr(socketserver, 'ThreadingUnixStreamServer', socketserver.BaseServer)):
    daemon_threads = True

    def __init__(self, endpoint, web):
        if not hasattr(socketserver, 'ThreadingUnixStreamServer'):
            raise RuntimeError('The Linux control socket is unavailable on this platform')
        self.web = web
        super().__init__(str(endpoint), ControlHandler)
        os.chmod(endpoint, 0o600)


class ControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            import struct
            if hasattr(socket, 'SO_PEERCRED'):
                pid, uid, gid = struct.unpack('3i', self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid():
                    return
            self.connection.settimeout(5)
            line = self.rfile.readline(4097)
            if len(line) > 4096:
                return
            request = json.loads(line)
            if request.get('op') != 'ticket':
                return
            ticket = self.server.web.state.issue_ticket(request.get('device', 'phone'))
            reply = dict(ticket, protocol=2, host='127.0.0.1', port=self.server.web.server_address[1], version=VERSION)
            self.wfile.write((json.dumps(reply) + '\n').encode())
        except Exception:
            self.wfile.write(b'{"error":"connection_unavailable"}\n')
