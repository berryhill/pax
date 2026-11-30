"""Principal-bound storage. Never accept a principal from a request payload."""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

from fastapi import HTTPException


def principal(header):
    scheme, _, token = header.partition(' ')
    if not header and os.getenv('FLEET_DEV_SINGLE_USER_ID'):
        return os.environ['FLEET_DEV_SINGLE_USER_ID']
    if scheme.lower() == 'bearer' and token:
        digest = hashlib.sha256(token.encode()).hexdigest()
        for user, expected in json.loads(os.getenv('FLEET_USER_TOKEN_HASHES', '{}')).items():
            if user and hmac.compare_digest(digest, expected):
                return user
        legacy = os.getenv('FLEET_BEARER_USER_ID')
        if legacy and hmac.compare_digest(token.encode(), os.getenv('FLEET_BEARER_TOKEN', '').encode()):
            return legacy
    raise HTTPException(401, 'Verified credential required')


def clean(text):
    text = re.sub(r'-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|$)', '[redacted]', text, flags=re.S)
    text = re.sub(r'(?i)(?:bearer\s+|(?:api[_-]?key|token|password|secret)\s*[\x22\x27:=\s]+)[^\s,;\x22\x27]+|(?:sk-|ghp_|AIza)[\w-]{8,}|(?<=://)[^/\s@]+:[^/\s@]+@', '[redacted]', text)
    return text[:8192]


class Memory:
    def __init__(self, root: Path):
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)
        path = root / 'memory.sqlite3'
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY);
        INSERT OR IGNORE INTO schema_migrations VALUES(1);
        CREATE TABLE IF NOT EXISTS users(user_id TEXT PRIMARY KEY, memory_enabled INTEGER NOT NULL DEFAULT 0, epoch INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS records(user_id TEXT REFERENCES users, id TEXT, session_id TEXT, kind TEXT, content TEXT, created REAL, expires REAL, PRIMARY KEY(user_id,id));
        CREATE INDEX IF NOT EXISTS by_user_kind ON records(user_id,kind,created DESC);
        ''')
        self.days = max(1,min(365,int(os.getenv('FLEET_RETENTION_DAYS','30'))))
        self.budget = max(1,min(8192,int(os.getenv('FLEET_MEMORY_CHARS','2400'))))
        self.sweep()

    def sweep(self):
        with self.db:
            self.db.execute('DELETE FROM records WHERE expires <= ?', (time.time(),))

    def settings(self, u):
        r = self.db.execute('SELECT memory_enabled,epoch FROM users WHERE user_id=?',(u,)).fetchone()
        return (bool(r[0]),r[1]) if r else (False,0)

    def enable(self,u,on):
        with self.db:
            self.db.execute('INSERT INTO users(user_id,memory_enabled) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET memory_enabled=excluded.memory_enabled, epoch=epoch+(memory_enabled!=excluded.memory_enabled)',(u,on))

    def put(self,u,sid,kind,text,identifier=None):
        if not self.settings(u)[0]:
            return None
        ident = identifier or uuid.uuid4().hex
        now = time.time()
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO records VALUES(?,?,?,?,?,?,?)',(u,ident,sid,kind,clean(text),now,now+self.days*86400))
        return ident

    def rows(self,u,query='',kind=None,identifier=None,limit=100):
        return [dict(r) for r in self.db.execute('SELECT id,session_id,kind,content,created,expires FROM records WHERE user_id=? AND expires>? AND instr(lower(content), lower(?))>0 AND (? IS NULL OR kind=?) AND (? IS NULL OR id=?) ORDER BY created DESC LIMIT ?', (u,time.time(),query,kind,kind,identifier,identifier,limit))]

    def briefing(self,u):
        return '\n'.join(r['content'] for r in self.rows(u,limit=24) if r['kind']!='job')[:self.budget] if self.settings(u)[0] else ''

    def forget(self,u,identifier=None,since=None,session=None):
        with self.db:
            self.db.execute('DELETE FROM records WHERE user_id=? AND (? IS NULL OR id=?) AND (? IS NULL OR created>=?) AND (? IS NULL OR session_id=?)',(u,identifier,identifier,since,since,session,session))
            self.db.execute('UPDATE users SET epoch=epoch+1 WHERE user_id=?',(u,))
