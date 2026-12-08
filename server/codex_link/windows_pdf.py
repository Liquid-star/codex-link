"""Run Poppler in a bounded Windows child process using the open file as input."""
from contextlib import contextmanager
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time
import uuid

import pywintypes
import win32api
import win32con
import win32job

from .security import ApiError


@contextmanager
def limit_process(pid):
    job = win32job.CreateJobObject(None, "Local\\CodexLinkPdf-" + uuid.uuid4().hex)
    try:
        settings = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        settings['ProcessMemoryLimit'] = 1024 ** 3
        basic = settings['BasicLimitInformation']
        basic['ActiveProcessLimit'] = 1
        basic['PerProcessUserTimeLimit'] = 20 * 10_000_000
        basic['LimitFlags'] = (win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY | win32job.JOB_OBJECT_LIMIT_PROCESS_TIME
                               | win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS | win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, settings)
        handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            handle.Close()
        yield
    finally:
        job.Close()


def feed_file(descriptor, target):
    try:
        with target:
            position = os.lseek(descriptor, 0, os.SEEK_CUR)
            try:
                os.lseek(descriptor, 0, os.SEEK_SET)
                remaining = os.fstat(descriptor).st_size
                while remaining:
                    block = os.read(descriptor, min(65536, remaining))
                    if not block:
                        return
                    target.write(block)
                    remaining -= len(block)
            finally:
                os.lseek(descriptor, position, os.SEEK_SET)
    except OSError:
        return
    finally:
        os.close(descriptor)


def collect_output(pipe, results, limit):
    try:
        results.put(pipe.read(limit + 1))
    except OSError:
        results.put(None)


def render_pdf(tool, arguments, descriptor, limit):
    executable = shutil.which(tool + '.exe')
    if not executable or not Path(executable).is_absolute():
        raise ApiError('pdf_unavailable', '电脑暂未提供PDF预览，可下载原文件阅读', 503)
    results = queue.Queue(1)
    workers = []
    deadline = time.monotonic() + 22
    try:
        with subprocess.Popen([executable, *arguments, '-'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as process:
            try:
                with limit_process(process.pid):
                    writer = threading.Thread(target=feed_file, args=(os.dup(descriptor), process.stdin), daemon=True)
                    reader = threading.Thread(target=collect_output, args=(process.stdout, results, limit), daemon=True)
                    for worker in (writer, reader):
                        worker.start()
                        workers.append(worker)
                    output = results.get(timeout=max(0.1, deadline - time.monotonic()))
                    if output is not None and len(output) > limit:
                        raise ApiError('pdf_preview_large', '这一页预览内容过大，可下载原文件', 413)
                    status = process.wait(timeout=max(0.1, deadline - time.monotonic()))
                    if output is None or status != 0:
                        raise ApiError('pdf_unreadable', 'PDF无法预览，可能已加密或内容不完整；仍可下载原文件', 422)
                    return output
            finally:
                if process.poll() is None:
                    process.kill()
                for worker in workers:
                    worker.join(timeout=3)
    except (queue.Empty, subprocess.TimeoutExpired) as error:
        raise ApiError('pdf_timeout', 'PDF预览准备超时，可重试或下载原文件', 503) from error
    except (OSError, pywintypes.error) as error:
        raise ApiError('pdf_unavailable', '电脑暂未提供PDF预览，可下载原文件阅读', 503) from error
