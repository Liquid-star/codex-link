"""Read-only PDF metadata and one-page previews; no full document over the wire."""
from collections import OrderedDict
import hashlib
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import threading
import time

from .security import ApiError

MAX_PAGE_BYTES = 2 * 1024 * 1024


class PdfPreview:
    def __init__(self):
        self.slots = threading.BoundedSemaphore(2)
        self.lock = threading.Lock()
        self.metadata_cache = OrderedDict()
        self.page_cache = OrderedDict()
        self.cached_bytes = 0
        self.checksum_cache = OrderedDict()

    @staticmethod
    def identity(info):
        values = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return hashlib.sha256(':'.join(map(str, values)).encode()).hexdigest()[:32]

    @staticmethod
    def run(tool, arguments, descriptor, limit):
        if os.name == 'nt':
            from .windows_pdf import render_pdf
            return render_pdf(tool, arguments, descriptor, limit)
        executable = Path('/usr/bin') / tool
        limiter = Path('/usr/bin/prlimit')
        if not executable.is_file() or not limiter.is_file():
            raise ApiError('pdf_unavailable', '电脑暂未提供PDF预览，可下载原文件阅读', 503)
        command = [str(limiter), '--as=1073741824', '--cpu=20', '--', str(executable),
                   *arguments, '/proc/self/fd/' + str(descriptor)]
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, pass_fds=(descriptor,), start_new_session=True,
                              env={'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C'}) as process:
            selector = selectors.DefaultSelector()
            selector.register(process.stdout, selectors.EVENT_READ)
            output = bytearray()
            deadline = time.monotonic() + 22
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ApiError('pdf_timeout', 'PDF预览准备超时，可重试或下载原文件', 503)
                    if not selector.select(min(remaining, .5)):
                        continue
                    part = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(output)))
                    if not part:
                        break
                    output.extend(part)
                    if len(output) > limit:
                        raise ApiError('pdf_preview_large', '这一页预览内容过大，可下载原文件', 413)
                if process.wait(timeout=max(.1, deadline - time.monotonic())) != 0:
                    raise ApiError('pdf_unreadable', 'PDF无法预览，可能已加密或内容不完整；仍可下载原文件', 422)
                return bytes(output)
            finally:
                selector.close()
                if process.poll() is None:
                    # This is exclusively the child process group we just created.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=3)

    def info(self, stream, file_info, name):
        identity = self.identity(file_info)
        if os.name == 'nt':
            offset = stream.tell()
            stream.seek(0)
            header = stream.read(5)
            stream.seek(offset)
        else:
            header = os.pread(stream.fileno(), 5, 0)
        if header != b'%PDF-':
            raise ApiError('not_pdf', '此文件不是可预览的PDF', 415)
        with self.lock:
            cached = self.metadata_cache.get(identity)
            if cached:
                self.metadata_cache.move_to_end(identity)
                return dict(cached, name=name)
        if not self.slots.acquire(blocking=False):
            raise ApiError('pdf_busy', '其他PDF页面正在准备中，请稍后重试', 503)
        try:
            text = self.run('pdfinfo', [], stream.fileno(), 65536).decode('utf-8', 'replace')
            match = re.search(r'^Pages:\s+(\d+)\s*$', text, re.MULTILINE)
            if not match or not 1 <= int(match[1]) <= 100000:
                raise ApiError('pdf_unreadable', '未能读取PDF页数，可下载原文件', 422)
            if self.identity(os.fstat(stream.fileno())) != identity:
                raise ApiError('file_changed', 'PDF在电脑端已变化，请重新打开', 409)
            result = {'pages': int(match[1]), 'bytes': file_info.st_size, 'version': identity}
            with self.lock:
                self.metadata_cache[identity] = result
                while len(self.metadata_cache) > 32:
                    self.metadata_cache.popitem(last=False)
            return dict(result, name=name)
        finally:
            self.slots.release()

    def cached_checksum(self, identity):
        with self.lock:
            checksum = self.checksum_cache.get(identity)
            if checksum:
                self.checksum_cache.move_to_end(identity)
            return checksum

    def remember_checksum(self, identity, checksum):
        with self.lock:
            self.checksum_cache[identity] = checksum
            self.checksum_cache.move_to_end(identity)
            while len(self.checksum_cache) > 32:
                self.checksum_cache.popitem(last=False)

    def checksum(self, stream, file_info):
        identity = self.identity(file_info)
        cached = self.cached_checksum(identity)
        if cached:
            return cached
        digest = hashlib.sha256()
        stream.seek(0)
        remaining = file_info.st_size
        while remaining:
            part = stream.read(min(65536, remaining))
            if not part:
                raise ApiError('file_changed', 'PDF在电脑端已变化，请重新下载', 409)
            digest.update(part)
            remaining -= len(part)
        stream.seek(0)
        if self.identity(os.fstat(stream.fileno())) != identity:
            raise ApiError('file_changed', 'PDF在电脑端已变化，请重新下载', 409)
        result = digest.hexdigest()
        self.remember_checksum(identity, result)
        return result

    def page(self, stream, file_info, page, version):
        metadata = self.info(stream, file_info, '')
        if version != metadata['version']:
            raise ApiError('file_changed', 'PDF在电脑端已更新，请重新打开', 409)
        if not isinstance(page, int) or not 1 <= page <= metadata['pages']:
            raise ApiError('bad_pdf_page', 'PDF页码不在有效范围内', 416)
        key = (version, page)
        with self.lock:
            cached = self.page_cache.get(key)
            if cached:
                self.page_cache.move_to_end(key)
                return cached
        if not self.slots.acquire(blocking=False):
            raise ApiError('pdf_busy', '其他PDF页面正在准备中，请稍后重试', 503)
        try:
            data = self.run('pdftoppm', ['-f', str(page), '-l', str(page), '-singlefile',
                            '-scale-to', '2200', '-jpeg', '-jpegopt', 'quality=78'], stream.fileno(), MAX_PAGE_BYTES)
            if not data.startswith(b'\xff\xd8\xff'):
                raise ApiError('pdf_unreadable', '这一页未能生成预览，可重试或下载原文件', 422)
            if self.identity(os.fstat(stream.fileno())) != version:
                raise ApiError('file_changed', 'PDF在电脑端已变化，请重新打开', 409)
            with self.lock:
                previous = self.page_cache.pop(key, None)
                if previous:
                    self.cached_bytes -= len(previous)
                self.page_cache[key] = data
                self.cached_bytes += len(data)
                while self.cached_bytes > 16 * 1024 * 1024 or len(self.page_cache) > 24:
                    _, removed = self.page_cache.popitem(last=False)
                    self.cached_bytes -= len(removed)
            return data
        finally:
            self.slots.release()
