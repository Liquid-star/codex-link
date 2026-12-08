#!/usr/bin/env python3
"""Install a signed client's checksum-verified backend into its own user directory."""
import argparse
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import stat
import tempfile
import uuid
import zipfile


def private(path):
    if path.is_symlink():
        raise ValueError('Install directory must not be a symlink')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError('Install directory ownership mismatch')
    path.chmod(0o700)
    return path


def _install_locked(archive, expected_hash, base):
    if len(expected_hash) != 64 or any(value not in '0123456789abcdef' for value in expected_hash):
        raise ValueError('Invalid archive checksum')
    base = private(base)
    releases = private(base / 'releases')
    descriptor = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW)
    stage = None
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024:
            raise ValueError('Invalid backend archive')
        actual = hashlib.sha256(stream.read()).hexdigest()
        if actual != expected_hash:
            raise ValueError('Backend checksum mismatch')
        stream.seek(0)
        with zipfile.ZipFile(stream) as bundle:
            entries = bundle.infolist()
            if not 1 <= len(entries) <= 100 or sum(item.file_size for item in entries) > 16 * 1024 * 1024:
                raise ValueError('Backend archive exceeds limits')
            names = []
            for item in entries:
                name = PurePosixPath(item.filename)
                if (name.is_absolute() or '..' in name.parts or '\\' in item.filename or item.is_dir()
                        or stat.S_ISLNK(item.external_attr >> 16) or item.file_size > 2 * 1024 * 1024):
                    raise ValueError('Unsafe backend archive entry')
                if not (item.filename == 'manifest.json' or item.filename.startswith(('server/', 'web/', 'licenses/'))):
                    raise ValueError('Unexpected backend archive entry')
                if item.filename in names:
                    raise ValueError('Duplicate backend entry')
                names.append(item.filename)
            manifest = json.loads(bundle.read('manifest.json'))
            if manifest.get('protocol') != 2 or not isinstance(manifest.get('files'), dict):
                raise ValueError('Unsupported backend protocol')
            if set(names) != set(manifest['files']) | {'manifest.json'}:
                raise ValueError('Backend manifest mismatch')
            release = releases / actual[:20]
            stage = Path(tempfile.mkdtemp(prefix='.stage-', dir=releases))
            try:
                for item in entries:
                    content = bundle.read(item)
                    if item.filename != 'manifest.json' and hashlib.sha256(content).hexdigest() != manifest['files'][item.filename]:
                        raise ValueError('Backend file checksum mismatch')
                    path = stage / item.filename
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(descriptor, 'wb') as output:
                        output.write(content)
                if release.exists():
                    if release.is_symlink() or release.stat().st_uid != os.getuid():
                        raise ValueError('Unexpected release path')
                    for name, checksum in manifest['files'].items():
                        path = release / name
                        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
                            raise ValueError('Existing release contents changed')
                    shutil.rmtree(stage)
                else:
                    os.replace(stage, release)
                stage = None
                current = base / 'current'
                if current.exists() and not current.is_symlink():
                    raise ValueError('Refusing to replace unrelated install path')
                if current.is_symlink() and current.resolve().parent != releases:
                    raise ValueError('Current install points outside managed releases')
                if current.is_symlink():
                    installed = json.loads((current / 'manifest.json').read_text())
                    def version(value):
                        if not isinstance(value, str) or not re.fullmatch(r'\d+\.\d+\.\d+', value):
                            raise ValueError('Invalid component version')
                        return tuple(map(int, value.split('.')))
                    if installed.get('protocol') != 2:
                        raise ValueError('Refusing automatic protocol downgrade')
                    if version(installed['version']) > version(manifest['version']):
                        return {'installed': False, 'version': installed['version'], 'protocol': 2,
                                'release': current.resolve().name, 'keptNewer': True}
                link = base / ('.current-' + uuid.uuid4().hex)
                link.symlink_to(Path('releases') / release.name)
                os.replace(link, current)
            finally:
                if stage is not None and stage.exists():
                    shutil.rmtree(stage)
    return {'installed': True, 'version': manifest['version'], 'protocol': 2, 'release': release.name}


def install(archive, expected_hash, base):
    base = private(Path(base))
    descriptor = os.open(base / '.install.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as lock:
        if os.fstat(lock.fileno()).st_uid != os.getuid():
            raise ValueError('Unexpected install lock owner')
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _install_locked(archive, expected_hash, base)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--base', type=Path, default=Path.home() / '.local/share/codex-link-public')
    args = parser.parse_args()
    try:
        print(json.dumps(install(args.archive, args.sha256, args.base)))
    except Exception:
        print('{"error":"install_failed","message":"连接组件校验或安装失败，现有程序已保留"}')
        raise SystemExit(1)


if __name__ == '__main__':
    main()
