"""Open local Windows files while holding their directory chain in place."""
from contextlib import ExitStack, contextmanager
import msvcrt
import os
from pathlib import Path
import re
import stat

import ntsecuritycon
import pywintypes
import win32api
import win32con
import win32file

from .security import ApiError

_DRIVE = re.compile(r"[A-Za-z]:\\")
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.I)
_PREFIX = "\\\\?\\"


def valid_name(name):
    return (bool(name) and not name.endswith((".", " "))
            and not _DEVICE.fullmatch(name.partition(".")[0].rstrip(" "))
            and all(char.isprintable() and char not in '<>:"/\\|?*' for char in name))


def local_path(path):
    return bool(_DRIVE.fullmatch(path.anchor)) and all(valid_name(part) for part in path.parts[1:])


def project_path_allowed(path):
    home = Path.home()
    if not local_path(path) or path == Path(path.anchor) or path == home or path in home.parents:
        return False
    if path.is_relative_to(home) and any(part.startswith(".") for part in path.relative_to(home).parts):
        return False
    private = [home / "AppData"]
    private.extend(Path(os.environ[key]) for key in ("SystemRoot", "ProgramData", "ProgramFiles", "ProgramFiles(x86)")
                   if os.environ.get(key))
    return not any(path.is_relative_to(directory) for directory in private)


def _open_handle(path, directory, stack):
    access = (ntsecuritycon.FILE_READ_ATTRIBUTES | ntsecuritycon.FILE_TRAVERSE
              if directory else win32con.GENERIC_READ)
    # Sharing reads and writes without delete access protects every opened
    # component from being renamed or replaced as we descend.
    handle = win32file.CreateFile(
        _PREFIX + str(path), access, win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
        None, win32con.OPEN_EXISTING,
        win32file.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
    stack.callback(handle.Close)
    attributes = win32file.GetFileInformationByHandle(handle)[0]
    if (attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or bool(attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
            or win32file.GetFileType(handle) != win32file.FILE_TYPE_DISK):
        raise ApiError('file_denied', '请选择项目里的普通文件或目录', 403)
    actual = win32file.GetFinalPathNameByHandle(handle, 0)
    if not actual.startswith(_PREFIX) or Path(actual[len(_PREFIX):]) != path:
        raise ApiError('file_denied', '文件或目录已变化，请重新打开', 403)
    return handle


@contextmanager
def open_local(path, directory=False):
    if not local_path(path):
        raise ApiError('bad_file_path', '请选择电脑上的本地文件或目录')
    with ExitStack() as stack:
        try:
            if win32file.GetDriveType(path.anchor) not in (
                    win32con.DRIVE_FIXED, win32con.DRIVE_REMOVABLE, win32con.DRIVE_CDROM, win32con.DRIVE_RAMDISK):
                raise ApiError('file_denied', '请选择电脑上的本地文件或目录', 403)
            for parent in reversed(path.parents):
                _open_handle(parent, True, stack)
            handle = _open_handle(path, directory, stack)
            if directory:
                descriptor = None
                info = path.stat()
            else:
                raw_handle = handle.Detach()
                try:
                    descriptor = msvcrt.open_osfhandle(raw_handle, os.O_RDONLY | os.O_BINARY)
                except OSError:
                    win32api.CloseHandle(raw_handle)
                    raise
                stack.callback(os.close, descriptor)
                info = os.fstat(descriptor)
        except (OSError, pywintypes.error, ValueError) as error:
            raise ApiError('file_not_found', '项目内没有此文件，或当前账号无法读取', 404) from error
        yield descriptor, path, info
