"""Local-only credentials, one-use SSH tickets, and durable mutation tracking."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading
import time


class ApiError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status

    def json(self):
        return {'error': self.code, 'message': self.message}


def private_directory(path):
    path = Path(path).expanduser().absolute()
    if path.is_symlink():
        raise RuntimeError('Private directory must not be a symlink')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == 'nt':
        from .windows_state import private_state_dir
        return private_state_dir(path)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError('Private directory ownership mismatch')
    os.chmod(path, 0o700)
    return path


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class SecureState:
    COOKIE = 'codex_link_session'

    def __init__(self, directory, instance):
        self.directory = private_directory(directory)
        self.instance = instance
        path = self.directory / 'private.sqlite3'
        self.lock = threading.RLock()
        if os.name == 'nt':
            from .windows_state import check_state_file
            if path.exists() or path.is_symlink():
                check_state_file(path)
            self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        else:
            if path.exists() and (path.is_symlink() or path.stat().st_uid != os.getuid()):
                raise RuntimeError('Private state ownership mismatch')
            old_mask = os.umask(0o077)
            try:
                self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            finally:
                os.umask(old_mask)
            os.chmod(path, 0o600)
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS tickets (
                hash TEXT PRIMARY KEY, device TEXT NOT NULL, expires REAL NOT NULL, instance TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions (
                hash TEXT PRIMARY KEY, device TEXT NOT NULL, csrf TEXT NOT NULL,
                expires REAL NOT NULL, instance TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS actions (
                id TEXT PRIMARY KEY, body_hash TEXT NOT NULL, state TEXT NOT NULL,
                result TEXT, created REAL NOT NULL, instance TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS skipped_async_questions (hash TEXT PRIMARY KEY NOT NULL);
        ''')
        with self.lock:
            self.db.execute("UPDATE actions SET state='uncertain' WHERE state='pending'")
            self.db.execute('DELETE FROM tickets WHERE instance != ? OR expires < ?', (instance, time.time()))
            self.db.execute('DELETE FROM sessions WHERE instance != ? OR expires < ?', (instance, time.time()))
            self.db.execute('DELETE FROM actions WHERE created < ?', (time.time() - 30 * 86400,))
        self.auth_attempts = []

    def issue_ticket(self, device='phone'):
        if not isinstance(device, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', device):
            raise ApiError('bad_device', '设备标识无效')
        token = secrets.token_urlsafe(32)
        expires = time.time() + 60
        with self.lock:
            self.db.execute('DELETE FROM tickets WHERE expires < ?', (time.time(),))
            self.db.execute('DELETE FROM tickets WHERE device=?', (device,))
            if self.db.execute('SELECT COUNT(*) FROM tickets').fetchone()[0] >= 64:
                raise ApiError('too_many_tickets', '连接请求过多，请稍后重试', 429)
            self.db.execute('INSERT INTO tickets VALUES (?,?,?,?)', (digest(token), device, expires, self.instance))
        return {'ticket': token, 'expiresAt': int(expires), 'instance': self.instance}

    def redeem(self, ticket, expected_instance):
        if not isinstance(ticket, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', ticket):
            raise ApiError('invalid_ticket', '连接校验已失效，请在手机中重新连接', 401)
        if not hmac.compare_digest(str(expected_instance), self.instance):
            raise ApiError('instance_changed', '电脑端已重启，请重新连接', 409)
        now = time.time()
        with self.lock:
            self.auth_attempts = [stamp for stamp in self.auth_attempts if stamp > now - 60]
            self.db.execute('BEGIN IMMEDIATE')
            try:
                row = self.db.execute('SELECT device,expires,instance FROM tickets WHERE hash=?', (digest(ticket),)).fetchone()
                self.db.execute('DELETE FROM tickets WHERE hash=?', (digest(ticket),))
                if not row or row[1] < now or not hmac.compare_digest(row[2], self.instance):
                    if len(self.auth_attempts) >= 60:
                        raise ApiError('auth_rate_limited', '连接请求过多，请稍后重试', 429)
                    self.auth_attempts.append(now)
                    raise ApiError('invalid_ticket', '连接校验已失效，请在手机中重新连接', 401)
                cookie, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                self.db.execute('DELETE FROM sessions WHERE device=?', (row[0],))
                self.db.execute('INSERT INTO sessions VALUES (?,?,?,?,?)',
                    (digest(cookie), row[0], csrf, now + 86400, self.instance))
                self.db.execute('COMMIT')
            except Exception:
                self.db.execute('ROLLBACK')
                raise
        return cookie

    def session(self, cookie):
        if not cookie or not re.fullmatch(r'[A-Za-z0-9_-]{43}', cookie):
            raise ApiError('unauthorized', '连接已过期，请在手机中重新连接', 401)
        with self.lock:
            row = self.db.execute('SELECT device,csrf,expires,instance FROM sessions WHERE hash=?', (digest(cookie),)).fetchone()
        if not row or row[2] < time.time() or not hmac.compare_digest(row[3], self.instance):
            raise ApiError('unauthorized', '连接已过期，请在手机中重新连接', 401)
        return {'device': row[0], 'csrf': row[1], 'expiresAt': int(row[2]), 'instance': row[3]}

    def revoke(self, cookie):
        with self.lock:
            self.db.execute('DELETE FROM sessions WHERE hash=?', (digest(cookie),))

    def check_csrf(self, cookie, value):
        session = self.session(cookie)
        if not isinstance(value, str) or not hmac.compare_digest(session['csrf'], value):
            raise ApiError('csrf_failed', '页面校验已失效，请重新连接', 403)
        return session

    def claim_action(self, identity, body):
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,80}', identity):
            raise ApiError('bad_action_id', '操作编号无效')
        body_hash = digest(json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False))
        with self.lock:
            row = self.db.execute('SELECT body_hash,state,result FROM actions WHERE id=?', (identity,)).fetchone()
            if row:
                if not hmac.compare_digest(row[0], body_hash):
                    raise ApiError('action_conflict', '操作编号与内容不一致，已阻止重复投递', 409)
                if row[1] == 'done':
                    return json.loads(row[2])
                if row[1] == 'pending':
                    raise ApiError('action_pending', '操作正在处理，请等待状态更新', 409)
                raise ApiError('action_uncertain', '上次投递结果尚未确认，请先检查会话，避免重复执行', 409)
            self.db.execute('INSERT INTO actions VALUES (?,?,?,?,?,?)',
                (identity, body_hash, 'pending', None, time.time(), self.instance))
        return None

    def lookup_action(self, identity, body):
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,80}', identity):
            raise ApiError('bad_action_id', '操作编号无效')
        body_hash = digest(json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False))
        with self.lock:
            row = self.db.execute('SELECT body_hash,state,result FROM actions WHERE id=?', (identity,)).fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(row[0], body_hash):
            raise ApiError('action_conflict', '操作编号与内容不一致，已阻止重复投递', 409)
        if row[1] == 'done':
            return json.loads(row[2])
        if row[1] == 'pending':
            raise ApiError('action_pending', '操作正在处理，请等待状态更新', 409)
        raise ApiError('action_uncertain', '上次投递结果尚未确认，请先检查会话，避免重复执行', 409)

    def finish_action(self, identity, result):
        with self.lock:
            self.db.execute("UPDATE actions SET state='done',result=? WHERE id=?",
                            (json.dumps(result, ensure_ascii=False), identity))

    def action_status(self, identity):
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,80}', identity):
            raise ApiError('bad_action_id', '操作编号无效')
        with self.lock:
            row = self.db.execute('SELECT state,result FROM actions WHERE id=?', (identity,)).fetchone()
        if row is None:
            return {'state': 'notFound'}
        return {'state': row[0], 'result': json.loads(row[1]) if row[1] else None}

    def uncertain_action(self, identity):
        with self.lock:
            self.db.execute("UPDATE actions SET state='uncertain' WHERE id=? AND state='pending'", (identity,))

    def cancel_unsent_action(self, identity):
        with self.lock:
            self.db.execute("DELETE FROM actions WHERE id=? AND state='pending'", (identity,))

    def async_question_skipped(self, key):
        with self.lock:
            return self.db.execute('SELECT 1 FROM skipped_async_questions WHERE hash=?', (key,)).fetchone() is not None

    def skip_async_question(self, key):
        with self.lock:
            self.db.execute('INSERT OR IGNORE INTO skipped_async_questions VALUES (?)', (key,))

    def close(self):
        with self.lock:
            self.db.close()
