"""Bounded reads of files under a native project directory."""
from contextlib import contextmanager
import heapq
from itertools import islice
import os
from pathlib import Path
import re
import stat

from .security import ApiError

if os.name == 'nt':
    from .windows_files import open_local, valid_name as valid_windows_name

PAGE_SIZE = 40
MAX_SCAN = 30000
MAX_FILE_BYTES = 128 * 1024 * 1024
UPLOAD_DOCUMENT_BYTES = 12 * 1024 * 1024
TEXT_PREVIEW_BYTES = 32768
IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}
TEXT_EXTENSIONS = {'.txt', '.md', '.rst', '.log', '.py', '.js', '.ts', '.jsx', '.tsx', '.css',
                   '.html', '.json', '.jsonl', '.csv', '.tsv', '.yaml', '.yml', '.toml', '.ini',
                   '.tex', '.bib', '.sh', '.c', '.cpp', '.h', '.rs', '.go', '.java', '.sql'}


def safe_name(value):
    try:
        return (bool(value) and not value.startswith('.') and len(value.encode('utf-8')) <= 255
                and all(char.isprintable() for char in value) and '\\' not in value
                and (os.name != 'nt' or valid_windows_name(value)))
    except UnicodeError:
        return False


def uploaded_document_path(identity, name):
    if (not isinstance(identity, str) or not re.fullmatch(r'[a-f0-9]{32}', identity)
            or not isinstance(name, str) or '/' in name or not safe_name(name)):
        raise ApiError('bad_attachment', '附件名称或标识无效')
    return f'{identity}/{name}'


def path_parts(value):
    if not isinstance(value, str) or len(value) > 1600:
        raise ApiError('bad_file_path', '项目文件路径无效')
    parts = value.split('/') if value else []
    if len(parts) > 30 or not all(safe_name(part) for part in parts):
        raise ApiError('bad_file_path', '请选择项目内可见的文件和目录')
    return parts


def file_kind(name):
    ext = Path(name).suffix.lower()
    if ext == '.pdf':
        return 'pdf'
    if ext in IMAGE_EXTENSIONS:
        return 'image'
    if ext in TEXT_EXTENSIONS or name in ('Makefile', 'Dockerfile', 'README', 'LICENSE'):
        return 'text'
    return 'file'


@contextmanager
def open_entry(root, relative, directory=False):
    parts = path_parts(relative)
    if not directory and not parts:
        raise ApiError('bad_file_path', '请选择一个文件')
    path = root.joinpath(*parts)
    if os.name == 'nt':
        with open_local(path, directory) as (descriptor, path, info):
            if not directory and info.st_size > MAX_FILE_BYTES:
                raise ApiError('file_too_large', '文件超过 128 MB，请在电脑端打开', 413)
            yield descriptor, path, info
        return
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = None
    try:
        try:
            descriptor = os.open(root, directory_flags)
            for index, name in enumerate(parts):
                flags = (directory_flags if directory or index < len(parts) - 1
                         else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                child = os.open(name, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            info = os.fstat(descriptor)
            actual = Path(os.readlink('/proc/self/fd/' + str(descriptor)))
        except OSError as error:
            raise ApiError('file_not_found', '项目内没有此文件，或当前账号无法读取', 404) from error
        if actual != path or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            raise ApiError('file_denied', '文件或目录已变化，请重新打开', 403)
        if not directory and info.st_size > MAX_FILE_BYTES:
            raise ApiError('file_too_large', '文件超过 128 MB，请在电脑端打开', 413)
        yield descriptor, path, info
    finally:
        if descriptor is not None:
            os.close(descriptor)


def list_directory(root, relative, after=None):
    def entries(scan):
        for index, entry in enumerate(islice(scan, MAX_SCAN + 1)):
            if index >= MAX_SCAN:
                raise ApiError('directory_large', '此目录的条目过多，请在电脑端查看', 413)
            if not safe_name(entry.name):
                continue
            if os.name == 'nt':
                try:
                    if entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                except FileNotFoundError:
                    continue
            is_dir = entry.is_dir(follow_symlinks=False)
            if not is_dir and not entry.is_file(follow_symlinks=False):
                continue
            key = (0 if is_dir else 1, entry.name)
            if after is not None and key <= after:
                continue
            yield key

    with open_entry(root, relative, directory=True) as (descriptor, path, _):
        with os.scandir(path if os.name == 'nt' else descriptor) as scan:
            page = heapq.nsmallest(PAGE_SIZE + 1, entries(scan))
        records = []
        for order, name in page[:PAGE_SIZE]:
            value = {'name': name, 'kind': 'directory' if order == 0 else file_kind(name)}
            if order:
                try:
                    info = (os.lstat(path / name) if os.name == 'nt'
                            else os.stat(name, dir_fd=descriptor, follow_symlinks=False))
                    if os.name == 'nt' and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    value['bytes'] = info.st_size
                except FileNotFoundError:
                    continue
            records.append(value)
    return records, page[PAGE_SIZE - 1] if len(page) > PAGE_SIZE else None
