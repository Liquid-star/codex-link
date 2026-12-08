#!/usr/bin/env python3
"""Private user-level gateway runtime. No root or public listener is needed."""
import argparse
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from codex_link import VERSION
from codex_link.http_server import ControlServer, WebServer
from codex_link.native import NativeEngine
from codex_link.security import SecureState, private_directory


def release_hash():
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for directory in ('server', 'web'):
        for path in sorted((root / directory).rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts or path.suffix == '.pyc':
                continue
            digest.update(str(path.relative_to(root)).encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:20]


def process_matches(info, state):
    try:
        process = Path('/proc', str(int(info['pid'])))
        if process.stat().st_uid != os.getuid():
            return False
        start = process.joinpath('stat').read_text().rsplit(')', 1)[1].split()[19]
        arguments = process.joinpath('cmdline').read_bytes().decode().split('\0')
        return (start == str(info['startTicks']) and 'serve' in arguments
                and str(state) in arguments and any(argument.endswith('/server/service.py') for argument in arguments))
    except (OSError, ValueError, KeyError):
        return False


def status(state):
    try:
        path = state / 'runtime.json'
        if path.is_symlink() or path.stat().st_uid != os.getuid():
            return None
        info = json.loads(path.read_text())
        if not process_matches(info, state) or info.get('host') != '127.0.0.1':
            return None
        connection = http.client.HTTPConnection('127.0.0.1', int(info['port']), timeout=2)
        try:
            connection.request('GET', '/health')
            response = connection.getresponse()
            data = json.loads(response.read(8192))
            if response.status != 200 or data.get('instance') != info.get('instance') or data.get('protocol') != 2:
                return None
        finally:
            connection.close()
        return info
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return None


def read_config(state):
    try:
        path = state / 'config.json'
        if path.is_symlink() or path.stat().st_uid != os.getuid():
            raise RuntimeError('Unsafe gateway configuration')
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def ticket(state, device):
    endpoint = state / 'control.sock'
    info = endpoint.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError('Unsafe control socket')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect(str(endpoint))
        connection.sendall((json.dumps({'op': 'ticket', 'device': device}) + '\n').encode())
        stream = connection.makefile('rb')
        line = stream.readline(4097)
        if len(line) > 4096:
            raise RuntimeError('Invalid gateway ticket response')
        result = json.loads(line)
        if result.get('protocol') != 2 or result.get('host') != '127.0.0.1' or 'ticket' not in result:
            raise RuntimeError('Gateway ticket unavailable')
        return result


def stop_owned(info, state):
    if not info or not process_matches(info, state):
        return
    os.kill(int(info['pid']), signal.SIGTERM)
    deadline = time.monotonic() + 8
    while process_matches(info, state) and time.monotonic() < deadline:
        time.sleep(.05)
    if process_matches(info, state):
        raise RuntimeError('Existing gateway is still stopping; its native App is untouched')


def ensure(args, state):
    lock_path = state / 'startup.lock'
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as lock:
        deadline = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('Gateway startup is busy')
                time.sleep(.1)
        current = status(state)
        expected = release_hash()
        if current is None:
            try:
                prior = json.loads((state / 'runtime.json').read_text())
            except (OSError, ValueError):
                prior = None
            if prior and process_matches(prior, state):
                raise RuntimeError('Gateway is running but not healthy; refusing to create a competing instance')
        if current and current.get('release') != expected:
            stop_owned(current, state)
            current = None
        if current is None:
            endpoint = state / 'control.sock'
            if endpoint.exists():
                info = endpoint.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise RuntimeError('Unexpected gateway control path')
                endpoint.unlink()
            log_path = state / 'gateway.log'
            if log_path.is_symlink():
                raise RuntimeError('Unexpected gateway log path')
            log_descriptor = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(log_descriptor, 'a') as log:
                subprocess.Popen([sys.executable, '-I', str(Path(__file__).resolve()), 'serve', '--state-dir', str(state)],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                    close_fds=True, cwd=str(Path.home()))
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                current = status(state)
                if current and current.get('release') == expected:
                    break
                time.sleep(.1)
            else:
                raise RuntimeError('Gateway did not become ready')
        return current if args.no_ticket else ticket(state, args.device)


def serve(state):
    instance = str(uuid.uuid4())
    secure = SecureState(state, instance)
    engine = NativeEngine(state, read_config(state), question_state=secure)
    root = Path(__file__).resolve().parents[1]
    web = WebServer(('127.0.0.1', 0), secure, engine, root / 'web')
    endpoint = state / 'control.sock'
    control = ControlServer(endpoint, web)
    stopped = threading.Event()
    for kind in (signal.SIGTERM, signal.SIGINT):
        signal.signal(kind, lambda signum, frame: stopped.set())
    for service in (web, control):
        threading.Thread(target=service.serve_forever, daemon=True).start()
    start_ticks = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
    info = {'protocol': 2, 'host': '127.0.0.1', 'port': web.server_address[1], 'instance': instance,
            'pid': os.getpid(), 'startTicks': start_ticks, 'release': release_hash(), 'version': VERSION}
    temporary = state / 'runtime.json.tmp'
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(info, stream)
    os.replace(temporary, state / 'runtime.json')
    try:
        stopped.wait()
    finally:
        engine.close()
        for service in (web, control):
            service.shutdown()
            service.server_close()
        secure.close()
        try:
            endpoint.unlink()
        except FileNotFoundError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('ensure', 'serve', 'status', 'stop'))
    parser.add_argument('--state-dir', default=str(Path.home() / '.local/state/codex-link-public'))
    parser.add_argument('--device', default='phone')
    parser.add_argument('--no-ticket', action='store_true')
    args = parser.parse_args()
    state = private_directory(args.state_dir)
    try:
        if args.command == 'serve':
            serve(state)
            return
        if args.command == 'ensure':
            result = ensure(args, state)
        elif args.command == 'status':
            result = status(state) or {'running': False}
        else:
            current = status(state)
            if current is None:
                try:
                    path = state / 'runtime.json'
                    if path.is_symlink() or path.stat().st_uid != os.getuid():
                        raise RuntimeError('Unsafe gateway runtime metadata')
                    current = json.loads(path.read_text())
                except FileNotFoundError:
                    current = None
            stop_owned(current, state)
            result = {'stopped': True}
        print(json.dumps(result, ensure_ascii=False))
    except Exception as error:
        # No exception detail from requests/credentials is written to stdout.
        print(json.dumps({'error': 'gateway_unavailable', 'message': str(error)[:220]}, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == '__main__':
    main()
