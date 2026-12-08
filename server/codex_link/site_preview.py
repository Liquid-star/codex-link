"""Private, per-window access to an explicitly opened HTTP loopback site."""
import base64
from dataclasses import dataclass, field
from email.parser import BytesHeaderParser
import hashlib
from html import escape
from http.client import HTTPConnection, HTTPException
from http.cookiejar import CookieJar
from http.cookies import SimpleCookie
import json
import re
import secrets
import select
import socket
import threading
import time
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit
from urllib.request import Request

from .security import ApiError, digest


HOST = re.compile(r'localhost:([1-9][0-9]{0,4})')
TICKET = re.compile(r'[A-Za-z0-9_-]{43}')
BOOT = '/.__codexlink_preview__/open'
SHELL = '/.__codexlink_preview__/browser/'
SHELL_ID = re.compile(r'[a-f0-9]{32}')
MAX_BODY = 8 * 1024 * 1024
SAFE = ('GET', 'HEAD')
METHODS = (*SAFE, 'POST', 'PUT', 'PATCH', 'DELETE')
REQUEST_HEADERS = ('Accept', 'Accept-Language', 'Content-Type', 'Range',
                   'If-None-Match', 'If-Modified-Since', 'If-Range', 'Last-Event-ID', 'X-Requested-With')
RESPONSE_HEADERS = ('Content-Type', 'Content-Encoding', 'Content-Disposition', 'Content-Range',
                    'Accept-Ranges', 'ETag', 'Last-Modified', 'Retry-After')
WS_PROTOCOL = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,100}")


def valid_target(path):
    return path.startswith('/') and not path.startswith('//') and '\\' not in path and not any(
        ord(char) < 33 or ord(char) > 126 for char in path)


def local_url(value):
    if not isinstance(value, str) or len(value) > 4096 or '\\' in value or any(ord(c) < 33 for c in value):
        raise ApiError('preview_address', '请输入电脑上的 HTTP 本机网页地址。', 400)
    try:
        url = urlsplit(value)
        port = url.port if url.port is not None else 80
    except ValueError as error:
        raise ApiError('preview_address', '本机网页地址无效。', 400) from error
    if (url.scheme != 'http' or url.hostname not in ('localhost', '127.0.0.1', '::1')
            or url.username is not None or url.password is not None
            or not 1 <= port <= 65535 or not re.fullmatch(r'(?i)(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?', url.netloc)
            or not valid_target(urlunsplit(('', '', url.path or '/', url.query, url.fragment)))):
        raise ApiError('preview_address', '请选择 HTTP localhost、127.0.0.1 或 [::1] 网页。', 400)
    return url, port


@dataclass
class Preview:
    owner: str
    authority: str
    source: str
    address: str
    port: int
    target: str
    opened: float
    shell: str = ''
    shell_id: str = ''
    device: str = ''
    recovery: str = ''
    revision: int = 1
    browser: str = ''
    used: float = 0
    revoked: threading.Event = field(default_factory=threading.Event)
    jar: CookieJar = field(default_factory=CookieJar)
    jar_lock: threading.Lock = field(default_factory=threading.Lock)


class SitePreviews:
    def __init__(self, state, gateway_port):
        self.state = state
        self.gateway_port = gateway_port
        self.items = {}
        self.lock = threading.Lock()

    def prune(self, now):
        for key, item in list(self.items.items()):
            if (item.used and now - item.used > 1800) or (not item.used and now - item.opened > 60):
                item.revoked.set()
                del self.items[key]

    def remember(self, ticket, item):
        for key, previous in list(self.items.items()):
            if previous.owner == item.owner and bool(previous.shell) == bool(item.shell):
                previous.revoked.set()
                del self.items[key]
        if len(self.items) >= 32:
            raise ApiError('preview_busy', '当前网页预览过多，请关闭后重试。', 429)
        self.items[digest(ticket)] = item

    def issue(self, payload, owner):
        if not isinstance(payload, dict):
            raise ApiError('preview_address', '本机网页地址无效。', 400)
        url, port = local_url(payload.get('url'))
        relay = payload.get('port')
        if type(relay) is not int or not 1 <= relay <= 65535 or port == self.gateway_port:
            raise ApiError('preview_address', '无法打开此本机端口。', 400)
        if url.path == BOOT or url.path.startswith(SHELL):
            raise ApiError('preview_address', '网页路径无效。', 400)
        ticket = secrets.token_urlsafe(32)
        now = time.monotonic()
        source = f'http://{url.netloc}'
        target = urlunsplit(('', '', url.path or '/', url.query, url.fragment))
        item = Preview(owner, f'localhost:{relay}', source, '::1' if url.hostname == '::1' else '127.0.0.1',
                       port, target, now)
        with self.lock:
            self.prune(now)
            self.remember(ticket, item)
        return {'ticket': ticket, 'path': BOOT}

    def handoff(self, payload, owner):
        if not isinstance(payload, dict):
            raise ApiError('preview_address', '网页预览参数无效。')
        original, target = payload.get('ticket'), payload.get('path')
        ports = (payload.get('port'), payload.get('shellPort'))
        if (not isinstance(original, str) or not TICKET.fullmatch(original)
                or not isinstance(target, str) or len(target) > 4096 or not valid_target(target)
                or urlsplit(target).path == BOOT or target.startswith(SHELL)
                or any(type(port) is not int or not 1 <= port <= 65535 for port in ports)
                or ports[0] == ports[1]):
            raise ApiError('preview_address', '网页预览参数无效。')
        authority, shell = (f'localhost:{port}' for port in ports)
        now = time.monotonic()
        ticket = secrets.token_urlsafe(32)
        key = secrets.token_hex(16)
        recovery = secrets.token_urlsafe(32)
        device = self.state.session(owner)['device']
        with self.lock:
            self.prune(now)
            parent = self.items.get(digest(original))
            if (not parent or parent.owner != owner or parent.shell or not parent.browser
                    or parent.authority in (authority, shell)):
                raise denied()
            page = Preview(owner, authority, parent.source, parent.address, parent.port, target, now,
                           shell=shell, shell_id=key, device=device, recovery=digest(recovery),
                           jar=parent.jar, jar_lock=parent.jar_lock)
            self.remember(ticket, page)
        return {'ticket': ticket, 'path': SHELL + key, 'recovery': recovery}

    def reattach(self, payload, owner):
        ticket = payload.get('ticket') if isinstance(payload, dict) else None
        recovery = payload.get('recovery') if isinstance(payload, dict) else None
        if not all(isinstance(value, str) and TICKET.fullmatch(value) for value in (ticket, recovery)):
            raise denied()
        device = self.state.session(owner)['device']
        with self.lock:
            now = time.monotonic()
            self.prune(now)
            item = self.items.get(digest(ticket))
            if (not item or not item.shell or item.device != device
                    or not secrets.compare_digest(item.recovery, digest(recovery))):
                raise denied()
            if item.owner != owner:
                item.owner = owner
                item.revision += 1
            if item.browser:
                item.used = now
        return {'ok': True}

    def shell_page(self, key, authority, cookies):
        if not SHELL_ID.fullmatch(key):
            raise denied()
        with self.lock:
            self.prune(time.monotonic())
            item = next((page for page in self.items.values() if page.shell_id == key
                         and page.shell == authority), None)
            if not item:
                raise denied()
            self.state.session(item.owner)
            value = cookies.get(cookie_name(item.authority))
            resume = bool(value and item.browser and secrets.compare_digest(digest(value.value), item.browser))
            if resume:
                item.used = time.monotonic()
            return item.authority, item.target if resume else '', item.revision

    def close(self, payload, owner):
        ticket = payload.get('ticket') if isinstance(payload, dict) else None
        if isinstance(ticket, str) and TICKET.fullmatch(ticket):
            with self.lock:
                key = digest(ticket)
                item = self.items.get(key)
                if item and item.owner == owner:
                    item.revoked.set()
                    del self.items[key]

    def redeem(self, ticket, authority, origin):
        if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
            raise denied()
        now = time.monotonic()
        with self.lock:
            self.prune(now)
            item = self.items.get(digest(ticket))
            if not item or item.authority != authority or item.browser:
                raise denied()
            allowed = (['http://' + item.shell],) if item.shell else (None, ['null'], ['http://' + authority])
            if origin not in allowed:
                raise denied()
            self.state.session(item.owner)
            cookie = secrets.token_urlsafe(32)
            item.browser, item.used = digest(cookie), now
            return item.target, cookie, item.shell

    def get(self, cookie, authority):
        if not TICKET.fullmatch(cookie):
            raise denied()
        hashed = digest(cookie)
        now = time.monotonic()
        with self.lock:
            self.prune(now)
            item = next((value for value in self.items.values()
                         if value.authority == authority and value.browser == hashed), None)
            if not item:
                raise denied()
            self.state.session(item.owner)
            item.used = now
            return item


def denied():
    return ApiError('preview_session', '网页预览已关闭，请回到会话重新打开。', 401)


def browser_host(handler):
    headers = handler.headers.get_all('Host') or []
    if len(headers) == 1:
        match = HOST.fullmatch(headers[0])
        if match and int(match.group(1)) <= 65535:
            return headers[0]
    return None


def cookie_name(authority):
    return 'codex_link_preview_' + authority.split(':')[1]


def redirect_target(site, path, location):
    try:
        absolute = urljoin(site.source + path, location)
        url, port = local_url(absolute)
    except (ValueError, ApiError):
        return None
    source = urlsplit(site.source)
    if port != site.port or (url.hostname == '::1') != (source.hostname == '::1'):
        return None
    target = urlunsplit(('', '', url.path or '/', url.query, url.fragment))
    return target if valid_target(target) else None


def response_security(handler, authority, shell=''):
    handler.send_header('Connection', 'close')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('Referrer-Policy', 'no-referrer')
    handler.send_header('X-DNS-Prefetch-Control', 'off')
    handler.send_header('Cross-Origin-Resource-Policy', 'same-origin')
    if not shell:
        handler.send_header('X-Frame-Options', 'SAMEORIGIN')
    handler.send_header('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    handler.send_header('Content-Security-Policy',
                        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
                        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; "
                        "media-src 'self' data: blob:; connect-src 'self' ws://" + authority + "; "
                        "frame-src 'self'; frame-ancestors 'self'" + (' http://' + shell if shell else '') + "; "
                        "worker-src blob:; object-src 'none'; base-uri 'self'; form-action 'self'")


def error_response(handler, authority, error, shell=''):
    body = error.message.encode()
    handler.send_response(error.status)
    response_security(handler, authority, shell)
    handler.send_header('Content-Type', 'text/plain; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    if handler.command != 'HEAD':
        handler.wfile.write(body)


def bootstrap(handler, authority):
    if handler.command != 'POST':
        raise denied()
    form = handler.read_body(4096)
    if handler.headers.get('Content-Type', '').split(';')[0] == 'application/x-www-form-urlencoded':
        payload = parse_qs(form.decode('ascii'), strict_parsing=True, max_num_fields=1)
        ticket = payload.get('ticket', [None])[0]
    else:
        payload = json.loads(form)
        ticket = payload.get('ticket') if isinstance(payload, dict) else None
    target, cookie, shell = handler.server.site_previews.redeem(ticket, authority, handler.headers.get_all('Origin'))
    handler.send_response(303)
    response_security(handler, authority, shell)
    handler.send_header('Set-Cookie', cookie_name(authority) + '=' + cookie + '; Path=/; HttpOnly; SameSite=Strict')
    handler.send_header('Location', target)
    handler.send_header('Content-Length', '0')
    handler.end_headers()


SHELL_SCRIPT = """(async () => {
  let frame = document.querySelector('iframe');
  const note = document.querySelector('[role=status]');
  const ticket = location.hash.slice(1);
  if (location.hash) history.replaceState(null, '', location.pathname);
  const origin = frame.dataset.origin;
  if (frame.dataset.target) {
    frame.src = origin + frame.dataset.target;
  } else if (/^[A-Za-z0-9_-]{43}$/.test(ticket)) {
    const form = document.createElement('form');
    form.method = 'POST';
    form.target = frame.name;
    form.action = origin + '/.__codexlink_preview__/open';
    const field = document.createElement('input');
    field.type = 'hidden';
    field.name = 'ticket';
    field.value = ticket;
    form.append(field);
    document.body.append(form);
    form.submit();
    form.remove();
  } else {
    try {
      const response = await fetch(location.pathname + '?resume=1', {credentials: 'same-origin', cache: 'no-store'});
      if (!response.ok) throw new Error('Preview ended');
      const {path} = await response.json();
      frame.src = origin + path;
    } catch (error) {
      note.textContent = '请回到 Codex Link 重新打开这个网页。';
      return;
    }
  }
  note.hidden = true;
  frame.hidden = false;
  let revision = Number(frame.dataset.revision);
  let failures = 0;
  let stopped = false;
  const watch = async () => {
    const request = new AbortController();
    const deadline = setTimeout(() => request.abort(), 4000);
    try {
      const response = await fetch(location.pathname + '?state=1',
                                   {credentials: 'same-origin', cache: 'no-store', signal: request.signal});
      if (response.status === 410) {
        note.classList.add('connection');
        note.textContent = '网页预览已结束，请在 Codex Link 重新打开。';
        note.hidden = false;
        stopped = true;
        return;
      }
      if (!response.ok) throw new Error('Preview offline');
      const state = await response.json();
      if (failures >= 2 || state.revision !== revision) {
        // Start a new document even when the destination, including its fragment, is unchanged.
        const next = frame.cloneNode(false);
        next.src = origin + state.path;
        frame.replaceWith(next);
        frame = next;
      }
      revision = state.revision;
      failures = 0;
      note.hidden = true;
    } catch (error) {
      if (++failures >= 2) {
        note.classList.add('connection');
        note.textContent = '主机连接暂时中断，重连后网页会自动恢复。';
        note.hidden = false;
      }
    } finally {
      clearTimeout(deadline);
      if (!stopped) setTimeout(watch, document.hidden ? 15000 : 3500);
    }
  };
  setTimeout(watch, 3500);
})();"""


def browser_shell(handler, authority, key):
    if handler.command not in SAFE:
        raise denied()
    identity, _, query = key.partition('?')
    if query not in ('', 'resume=1', 'state=1'):
        raise denied()
    cookies = SimpleCookie(handler.headers.get('Cookie', ''))
    content, target, revision = handler.server.site_previews.shell_page(identity, authority, cookies)
    if query:
        if not target or handler.headers.get_all('Sec-Fetch-Site') not in (None, ['same-origin']):
            raise denied()
        return handler.json_reply({'path': target, 'revision': revision} if query == 'state=1' else {'path': target})
    origin = 'http://' + content
    nonce = secrets.token_urlsafe(16)
    body = (f'<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Codex Link 网页预览</title><style>body{margin:0;font:16px system-ui}p{margin:24px}'
            '.connection{position:fixed;top:12px;left:50%;transform:translateX(-50%);margin:0;padding:8px 14px;'
            'border-radius:8px;background:#f4ede4;color:#402c18;max-width:calc(100% - 42px);'
            'box-shadow:0 1px 6px #25100030;pointer-events:none}'
            'iframe{border:0;width:100%;height:100vh;height:100dvh}</style>'
            '<p role="status">正在打开电脑网页…</p>'
            f'<iframe name="preview" title="电脑网页" hidden data-origin="{origin}" '
            f'data-target="{escape(target, quote=True)}" data-revision="{revision}" '
            'sandbox="allow-scripts allow-same-origin allow-forms"></iframe>'
            f'<script nonce="{nonce}">{SHELL_SCRIPT}</script></html>').encode()
    handler.send_response(200)
    handler.send_header('Connection', 'close')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('X-Frame-Options', 'DENY')
    handler.send_header('Referrer-Policy', 'origin')
    handler.send_header('Content-Security-Policy',
                        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; style-src 'unsafe-inline'; "
                        f"frame-src {origin}; form-action {origin}; connect-src 'self'; script-src 'nonce-{nonce}'")
    handler.send_header('Content-Type', 'text/html; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    if handler.command != 'HEAD':
        handler.wfile.write(body)


def proxy(handler, authority):
    handler.close_connection = True
    shell = ''
    try:
        path = handler.path
        if not valid_target(path) or '#' in path or handler.command not in METHODS:
            raise ApiError('preview_request', '网页请求格式无效。', 400)
        if path == BOOT:
            return bootstrap(handler, authority)
        if path.startswith(SHELL):
            return browser_shell(handler, authority, path[len(SHELL):])
        origins = handler.headers.get_all('Origin')
        cookies = SimpleCookie(handler.headers.get('Cookie', ''))
        morsel = cookies.get(cookie_name(authority))
        site = handler.server.site_previews.get(morsel.value if morsel else '', authority)
        shell = site.shell
        site_header = handler.headers.get_all('Sec-Fetch-Site')
        destination = handler.headers.get_all('Sec-Fetch-Dest')
        from_shell = bool(shell and site_header == ['same-site'] and destination in (None, ['iframe'], ['frame'])
                          and handler.command in SAFE and origins is None)
        if (origins not in (None, ['http://' + authority]) or handler.command not in SAFE and origins is None
                or shell and destination == ['document']
                or site_header not in (None, ['same-origin'], ['none']) and not from_shell):
            raise ApiError('preview_origin', '只允许访问当前网页。', 403)
        if handler.headers.get_all('Upgrade'):
            return websocket(handler, site, path, origins is not None)
        body = None
        if handler.command not in SAFE:
            body = handler.read_body(MAX_BODY)
        elif handler.headers.get('Transfer-Encoding') or handler.headers.get('Content-Length') not in (None, '0'):
            raise ApiError('preview_request', '网页请求格式无效。', 400)
        return forward(handler, authority, site, path, body, origins is not None)
    except ApiError as error:
        error_response(handler, authority, error, shell)
    except (ValueError, UnicodeError):
        error_response(handler, authority, ApiError('preview_request', '网页请求格式无效。', 400), shell)
    except OSError:
        pass


def upstream_request(handler, site, path, has_origin):
    headers = {}
    for name in REQUEST_HEADERS:
        values = handler.headers.get_all(name) or []
        if len(values) == 1 and '\r' not in values[0] and '\n' not in values[0]:
            headers[name] = values[0]
    headers.update({'Host': urlsplit(site.source).netloc, 'Connection': 'close', 'Accept-Encoding': 'identity'})
    if has_origin:
        headers['Origin'] = site.source
    request = Request(site.source + path, method=handler.command)
    with site.jar_lock:
        site.jar.add_cookie_header(request)
    cookie = request.get_header('Cookie')
    if cookie and '\r' not in cookie and '\n' not in cookie:
        headers['Cookie'] = cookie
    return request, headers


def forward(handler, authority, site, path, body, has_origin):
    request, headers = upstream_request(handler, site, path, has_origin)
    channel = HTTPConnection(site.address, site.port, timeout=8)
    started = False
    try:
        channel.connect()
        channel.sock.settimeout(65)
        channel.request(handler.command, path, body=body, headers=headers)
        result = channel.getresponse()
        with site.jar_lock:
            site.jar.extract_cookies(result, request)
        redirect = None
        if 300 <= result.status < 400 and result.getheader('Location'):
            redirect = redirect_target(site, path, result.getheader('Location'))
            if redirect is None:
                raise ApiError('preview_redirect', '此跳转指向其它地址，请从会话单独打开该网页。', 403)
        handler.send_response(result.status)
        response_security(handler, authority, site.shell)
        for name in RESPONSE_HEADERS:
            values = result.headers.get_all(name) or []
            if len(values) == 1 and '\n' not in values[0] and '\r' not in values[0]:
                handler.send_header(name, values[0])
        if result.length is not None:
            handler.send_header('Content-Length', str(result.length))
        if redirect:
            handler.send_header('Location', redirect)
        handler.end_headers()
        started = True
        if handler.command != 'HEAD':
            for chunk in iter(lambda: result.read1(65536), b''):
                if site.revoked.is_set():
                    break
                handler.wfile.write(chunk)
                site.used = time.monotonic()
    except (HTTPException, OSError, ValueError):
        if not started:
            raise ApiError('preview_offline', '这台电脑上的网页暂时不可访问。', 502)
    finally:
        channel.close()


def websocket(handler, site, path, has_origin):
    key = handler.headers.get('Sec-WebSocket-Key', '')
    upgrade = [value.lower() for value in handler.headers.get_all('Upgrade') or []]
    protocols = [item.strip() for item in handler.headers.get('Sec-WebSocket-Protocol', '').split(',') if item.strip()]
    if (handler.command != 'GET' or not has_origin or upgrade != ['websocket']
            or handler.headers.get_all('Sec-WebSocket-Version') != ['13']
            or handler.headers.get_all('Sec-WebSocket-Key') != [key]
            or not re.fullmatch(r'[A-Za-z0-9+/]{22}==', key)
            or handler.headers.get('Content-Length') not in (None, '0') or handler.headers.get('Transfer-Encoding')
            or len(protocols) > 12 or any(not WS_PROTOCOL.fullmatch(value) for value in protocols)):
        raise ApiError('preview_websocket', '网页的实时连接格式无效。', 400)
    _, headers = upstream_request(handler, site, path, True)
    headers.update({'Connection': 'Upgrade', 'Upgrade': 'websocket', 'Sec-WebSocket-Version': '13',
                    'Sec-WebSocket-Key': key})
    if protocols:
        headers['Sec-WebSocket-Protocol'] = ', '.join(protocols)
    connected = False
    try:
        with socket.create_connection((site.address, site.port), timeout=8) as upstream:
            message = [f'GET {path} HTTP/1.1', *[f'{name}: {value}' for name, value in headers.items()]]
            upstream.sendall(('\r\n'.join(message) + '\r\n\r\n').encode('latin-1'))
            response = bytearray()
            while b'\r\n\r\n' not in response:
                data = upstream.recv(4096)
                if not data or len(response) + len(data) > 32768:
                    raise ValueError('Incomplete handshake')
                response.extend(data)
            header, extra = bytes(response).split(b'\r\n\r\n', 1)
            status, fields = header.split(b'\r\n', 1)
            reply = BytesHeaderParser().parsebytes(fields)
            accepted = base64.b64encode(hashlib.sha1(
                (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii')).digest()).decode('ascii')
            selected = reply.get_all('Sec-WebSocket-Protocol') or []
            if (not status.startswith(b'HTTP/1.1 101 ') or reply.get_all('Sec-WebSocket-Accept') != [accepted]
                    or reply.get('Upgrade', '').lower() != 'websocket' or reply.get('Sec-WebSocket-Extensions')
                    or selected and (len(selected) != 1 or selected[0] not in protocols)):
                raise ValueError('Rejected handshake')
            handler.send_response(101)
            handler.send_header('Upgrade', 'websocket')
            handler.send_header('Connection', 'Upgrade')
            handler.send_header('Sec-WebSocket-Accept', accepted)
            if selected:
                handler.send_header('Sec-WebSocket-Protocol', selected[0])
            handler.end_headers()
            connected = True
            if extra:
                handler.wfile.write(extra)
            browser = handler.connection
            last = time.monotonic()
            while not site.revoked.is_set() and time.monotonic() - last < 180:
                readable, _, _ = select.select((browser, upstream), (), (), 1)
                for source in readable:
                    chunk = source.recv(65536)
                    if not chunk:
                        return
                    (upstream if source is browser else browser).sendall(chunk)
                    last = site.used = time.monotonic()
    except (OSError, ValueError):
        if not connected:
            raise ApiError('preview_websocket', '网页的实时连接未建立。', 502)
