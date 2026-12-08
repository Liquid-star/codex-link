#!/usr/bin/env python3
"""Read-only, isolated-Python preflight shared by the APK and release checks.

Compatible host updates win over the bundled copy. Never downgrade a newer
protocol or a component which explicitly requires a newer Android client.
"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d+\.\d+\.\d+', value):
        raise ValueError('Invalid component version')
    return tuple(map(int, value.split('.')))


def check(base=None, minimum='0.2.0', client=3):
    base = Path(base or Path.home() / '.local/share/codex-link-public')
    current = base / 'current'
    if not current.exists() and not current.is_symlink():
        return 'install'
    try:
        for directory in (base, base / 'releases'):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                return 'incompatible'
        release = current.resolve(strict=True)
        if (not current.is_symlink() or release.parent != (base / 'releases').resolve()
                or not re.fullmatch(r'[a-f0-9]{20}', release.name)):
            return 'incompatible'
        manifest_path = release / 'manifest.json'
        info = manifest_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 65536:
            return 'incompatible'
        manifest = json.loads(manifest_path.read_bytes())
        installed = version(manifest['version'])
        if manifest.get('protocol') != 2 or manifest.get('minimumAndroidCode', 1) > client:
            return 'incompatible'
        if installed < version(minimum):
            return 'install'
        files = manifest.get('files')
        if not isinstance(files, dict) or not 1 <= len(files) <= 100 or 'server/service.py' not in files:
            return 'incompatible'
        total = 0
        for name, checksum in files.items():
            relative = PurePosixPath(name)
            if relative.is_absolute() or '..' in relative.parts or '\\' in name:
                return 'incompatible'
            path = release / name
            info = path.lstat()
            total += info.st_size
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
                    or info.st_size > 2 * 1024 * 1024 or total > 16 * 1024 * 1024
                    or path.resolve().parent != path.parent.resolve()
                    or not path.resolve().is_relative_to(release)
                    or hashlib.sha256(path.read_bytes()).hexdigest() != checksum):
                return 'incompatible'
        return 'ready'
    except (OSError, ValueError, TypeError, KeyError):
        return 'incompatible'


if __name__ == '__main__':
    print(check())
