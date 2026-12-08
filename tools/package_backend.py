#!/usr/bin/env python3
"""Build a small dependency-free backend archive; include only explicit source assets."""
import hashlib
import json
from pathlib import Path
import shutil
import zipfile

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT / 'server'))
from codex_link import VERSION


def package(destination=None):
    assets = Path(destination) if destination is not None else ROOT / 'android/app/src/main/assets'
    assets.mkdir(parents=True, exist_ok=True)
    files = {}
    for directory in ('server', 'web'):
        for path in sorted((ROOT / directory).rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc':
                if path.is_symlink():
                    raise RuntimeError('Backend source contains a symlink')
                files[str(path.relative_to(ROOT))] = path.read_bytes()
    manifest = {'version': VERSION, 'protocol': 2, 'minimumAndroidCode': 3,
                'remoteViewApi': 1,
                'files': {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
    output = assets / 'backend.zip'
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            item = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            item.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(item, data)
        item = zipfile.ZipInfo('manifest.json', date_time=(2026, 1, 1, 0, 0, 0))
        item.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(item, json.dumps(manifest, sort_keys=True))
    checksum = hashlib.sha256(output.read_bytes()).hexdigest()
    (assets / 'backend.sha256').write_text(checksum + '\n')
    (assets / 'backend-info.json').write_text(json.dumps({'version': VERSION, 'protocol': 2}) + '\n')
    shutil.copyfile(ROOT / 'tools/install_backend.py', assets / 'install_backend.py')
    shutil.copyfile(ROOT / 'tools/check_backend.py', assets / 'check_backend.py')
    return output, checksum


if __name__ == '__main__':
    output, checksum = package()
    print(json.dumps({'archive': str(output), 'sha256': checksum, 'files_are_public_source_only': True}))
