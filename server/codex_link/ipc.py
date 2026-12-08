"""Owned Unix IPC framing used by the native desktop App.

No remote listener is created here. A peer must have the current Unix uid.
"""
import json
import os
from pathlib import Path
import socket
import select
import stat
import struct
import threading
import time
import uuid

from .security import ApiError


class IpcConnection:
    def __init__(self, endpoint, on_message=None, on_disconnect=None, max_frame=64 * 1024 * 1024,
                 allow_group_parent=False, expected_peer_executables=('/usr/lib/chatgpt/ChatGPT',)):
        self.endpoint = str(endpoint) if os.name == 'nt' else Path(endpoint)
        self.on_message = on_message or (lambda message: None)
        self.on_disconnect = on_disconnect or (lambda: None)
        self.max_frame = max_frame
        self.allow_group_parent = allow_group_parent
        self.expected_peer_executables = expected_peer_executables
        self.pending = {}
        self.cv = threading.Condition()
        self.write_lock = threading.Lock()
        self.socket = None
        self.alive = False

    def connect(self):
        if os.name == 'nt':
            from .windows_ipc import WindowsPipe
            channel = WindowsPipe.connect(self.endpoint)
            self.peer = channel.peer
        else:
            channel = self._connect_unix()
        self.socket = channel
        self.alive = True
        threading.Thread(target=self._reader, name='native-ipc-reader', daemon=True).start()
        return self

    def _connect_unix(self):
        info = self.endpoint.lstat()
        parent = self.endpoint.parent.lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or parent.st_mode & (0o002 if self.allow_group_parent else 0o022)):
            raise ApiError('unsafe_native_socket', '原生 App 的本机通道权限异常，已停止连接', 503)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(5)
        try:
            sock.connect(str(self.endpoint))
            if not hasattr(socket, 'SO_PEERCRED'):
                raise RuntimeError('Unix peer credential checking is required on this host')
            pid, uid, gid = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != os.getuid():
                raise ApiError('wrong_native_peer', '原生 App 的连接身份不匹配', 503)
            executable = str(Path('/proc', str(pid), 'exe').readlink())
            if executable not in self.expected_peer_executables:
                raise ApiError('wrong_native_peer', '本机通道未连接到受信任的原生 App', 503)
            self.peer = {'pid': pid, 'uid': uid}
            sock.settimeout(None)
        except Exception:
            sock.close()
            raise
        return sock

    def _read_exact(self, length):
        result = bytearray()
        while len(result) < length:
            data = self.socket.recv(min(length - len(result), 262144))
            if not data:
                raise EOFError('Native App disconnected')
            result.extend(data)
        return bytes(result)

    def _reader(self):
        try:
            while self.alive:
                length = struct.unpack('<I', self._read_exact(4))[0]
                if not 0 < length <= self.max_frame:
                    raise ValueError('Native IPC frame exceeds limit')
                message = json.loads(self._read_exact(length))
                if not isinstance(message, dict):
                    raise ValueError('Unexpected IPC message')
                identity = message.get('requestId', message.get('id'))
                with self.cv:
                    if identity in self.pending and message.get('type') == 'response':
                        self.pending[identity] = message
                        self.cv.notify_all()
                        continue
                    if identity in self.pending and ('result' in message or 'error' in message) and 'method' not in message:
                        self.pending[identity] = message
                        self.cv.notify_all()
                        continue
                self.on_message(message)
        except Exception:
            pass
        finally:
            self.alive = False
            with self.cv:
                self.cv.notify_all()
            self.on_disconnect()

    def send(self, message):
        data = json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode()
        if len(data) > self.max_frame:
            raise ApiError('message_too_large', '消息超过本机通道限制', 413)
        deadline = time.monotonic() + 5
        if not self.write_lock.acquire(timeout=5):
            raise ApiError('delivery_uncertain', '本机通道繁忙，请先检查会话状态', 503)
        try:
            if not self.alive:
                raise ApiError('native_disconnected', '原生 App 未连接，请稍后重试', 503)
            view = memoryview(struct.pack('<I', len(data)) + data)
            try:
                if os.name == 'nt':
                    self.socket.send_until(view, deadline)
                    return
                while view:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([], [self.socket], [], max(0, remaining))[1]:
                        raise TimeoutError('Native IPC write timed out')
                    try:
                        count = self.socket.send(view, socket.MSG_DONTWAIT)
                    except BlockingIOError:
                        continue
                    if not count:
                        raise EOFError('Native IPC closed during write')
                    view = view[count:]
            except Exception:
                self.close()
                raise ApiError('delivery_uncertain', '本机通道传输中断，请先检查会话状态', 503)
        finally:
            self.write_lock.release()

    def exchange(self, message, timeout=20):
        identity = message.get('requestId', message.get('id'))
        if not identity:
            raise ValueError('Request identity is required')
        with self.cv:
            if identity in self.pending:
                raise ApiError('duplicate_request', '相同操作正在处理，请等待状态更新', 409)
            self.pending[identity] = None
            try:
                self.send(message)
                deadline = time.monotonic() + timeout
                while self.pending.get(identity) is None:
                    if not self.alive:
                        raise ApiError('delivery_uncertain', '与原生 App 的连接中断，请先检查会话状态', 503)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ApiError('delivery_uncertain', '原生 App 尚未确认操作，请先检查会话状态', 504)
                    self.cv.wait(remaining)
                return self.pending[identity]
            finally:
                self.pending.pop(identity, None)

    def close(self):
        self.alive = False
        if self.socket:
            if os.name != 'nt':
                try:
                    self.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.socket.close()
        with self.cv:
            self.cv.notify_all()


def request_id():
    return str(uuid.uuid4())
