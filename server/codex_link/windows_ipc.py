"""Local Windows transport for the tested desktop Codex build."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import threading
import time
import winreg

import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32pipe
import win32security
import winerror

PIPE_ROOT = "\\\\.\\pipe\\"
DESKTOP_PIPE = PIPE_ROOT + "codex-ipc"
TOOLS_NAME = re.compile(r"codex-app-tools-[a-f0-9-]{36}", re.I)
TESTED_APP_VERSION = "26.1106.6628.0"
SECURITY_IDENTIFICATION = 0x00010000
KERNEL = ctypes.WinDLL("kernel32", use_last_error=True)
KERNEL.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
KERNEL.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]


def desktop_executable():
    return (Path(os.environ["ProgramFiles"]) / "WindowsApps"
            / f"OpenAI.Codex_{TESTED_APP_VERSION}_x64__2p2nqsd0c76g0" / "app" / "ChatGPT.exe")


def _process_sid(process):
    token = win32security.OpenProcessToken(process, win32con.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()


def current_sid():
    return _process_sid(win32api.GetCurrentProcess())


def native_machine_identity():
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
        machine = winreg.QueryValueEx(key, "MachineGuid")[0]
    return machine + ":" + win32security.ConvertSidToStringSid(current_sid())


def tools_endpoints():
    active = os.environ.get("CODEX_APP_TOOLS_PIPE_PATH", "")
    if active.startswith(PIPE_ROOT) and TOOLS_NAME.fullmatch(active[len(PIPE_ROOT):]):
        return [active]
    return [PIPE_ROOT + name for name in sorted(os.listdir(PIPE_ROOT)) if TOOLS_NAME.fullmatch(name)][:16]


def _peer(handle):
    pid = win32pipe.GetNamedPipeServerProcessId(handle)
    process = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    try:
        if _process_sid(process) != current_sid():
            raise PermissionError("The desktop pipe belongs to another Windows user")
        length = wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(length.value)
        if not KERNEL.QueryFullProcessImageNameW(int(process), 0, path, ctypes.byref(length)):
            raise ctypes.WinError(ctypes.get_last_error())
        if os.path.normcase(path.value) != os.path.normcase(str(desktop_executable())):
            raise PermissionError("The pipe server is not the tested Codex desktop installation")
        return {"pid": pid}
    finally:
        process.Close()


class WindowsPipe:
    def __init__(self, handle):
        self.handle = handle
        self.peer = _peer(handle)
        self.lock = threading.Lock()
        self.active = 0
        self.closing = False

    @classmethod
    def connect(cls, endpoint):
        if not endpoint.startswith(PIPE_ROOT):
            raise ValueError("A local Windows pipe is required")
        if endpoint != DESKTOP_PIPE and not TOOLS_NAME.fullmatch(endpoint[len(PIPE_ROOT):]):
            raise ValueError("Unsupported Codex pipe name")
        win32pipe.WaitNamedPipe(endpoint, 4000)
        handle = win32file.CreateFile(
            endpoint, win32con.GENERIC_READ | win32con.GENERIC_WRITE, 0, None, win32con.OPEN_EXISTING,
            win32file.FILE_FLAG_OVERLAPPED | win32con.SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, None)
        try:
            return cls(handle)
        except BaseException:
            handle.Close()
            raise

    def _transfer(self, function, data, timeout_ms):
        operation = pywintypes.OVERLAPPED()
        operation.hEvent = win32event.CreateEvent(None, True, False, None)
        handle = None
        try:
            with self.lock:
                if self.closing:
                    raise EOFError("Native pipe closed")
                handle = self.handle
                self.active += 1
                code, _ = function(handle, data, operation)
            if code == winerror.ERROR_IO_PENDING:
                result = win32event.WaitForSingleObject(operation.hEvent, timeout_ms)
                if result == win32event.WAIT_TIMEOUT:
                    try:
                        win32file.CancelIo(handle)
                    except pywintypes.error:
                        pass
                    try:
                        win32file.GetOverlappedResult(handle, operation, True)
                    except pywintypes.error:
                        pass
                    raise TimeoutError("Native pipe write timed out")
                if result != win32event.WAIT_OBJECT_0:
                    raise OSError("Native pipe I/O wait failed")
            elif code != 0:
                raise OSError(code, "Native pipe I/O failed")
            return win32file.GetOverlappedResult(handle, operation, False)
        finally:
            if handle is not None:
                with self.lock:
                    self.active -= 1
                    if self.closing and self.active == 0:
                        self.handle.Close()
            operation.hEvent.Close()

    def recv(self, size):
        data = win32file.AllocateReadBuffer(size)
        count = self._transfer(win32file.ReadFile, data, win32event.INFINITE)
        return bytes(data[:count])

    def send_until(self, data, deadline):
        while data:
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise TimeoutError("Native pipe write timed out")
            count = self._transfer(win32file.WriteFile, bytes(data[:262144]), max(1, int(seconds * 1000)))
            if not count:
                raise EOFError("Native pipe closed during write")
            data = data[count:]

    def close(self):
        with self.lock:
            if self.closing:
                return
            self.closing = True
            if self.active:
                KERNEL.CancelIoEx(int(self.handle), None)
            else:
                self.handle.Close()
