import base64
import hashlib
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from flask import current_app
from flask.json.tag import TaggedJSONSerializer
from flask.sessions import SessionInterface, SessionMixin
from werkzeug.datastructures import CallbackDict

_serializer = TaggedJSONSerializer()
_sid_pattern = re.compile(r"^[A-Za-z0-9_-]{43}$")


def _cipher(secret):
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"vibe-fashion/server-session/v1",
    ).derive(secret.encode("utf-8") if isinstance(secret, str) else secret)
    return Fernet(base64.urlsafe_b64encode(key))


def _identifier(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


@contextmanager
def _database(path):
    connection = sqlite3.connect(path, timeout=10)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


class ServerSession(CallbackDict, SessionMixin):
    def __init__(self, initial=None, sid=None):
        def changed(_):
            self.modified = True

        super().__init__(initial, changed)
        self.sid = sid
        self.modified = False


class SQLiteSessionInterface(SessionInterface):
    def __init__(self, path):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with _database(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS web_sessions "
                "(id TEXT PRIMARY KEY, payload BLOB, expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS auth_flows "
                "(id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload BLOB NOT NULL, expires INTEGER NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS order_guards "
                "(profile_hash TEXT PRIMARY KEY, order_number TEXT NOT NULL, created INTEGER NOT NULL)"
            )

    def _seal(self, value):
        return _cipher(current_app.secret_key).encrypt(_serializer.dumps(value).encode("utf-8"))

    def _unseal(self, value):
        return _serializer.loads(_cipher(current_app.secret_key).decrypt(value).decode("utf-8"))

    def _revoke(self, sid, lifetime):
        if not sid or not _sid_pattern.fullmatch(sid):
            return
        with _database(self.path) as db:
            db.execute(
                "INSERT INTO web_sessions (id, payload, expires, revoked) VALUES (?, NULL, ?, 1) "
                "ON CONFLICT(id) DO UPDATE SET payload=NULL, expires=excluded.expires, revoked=1",
                (_identifier(sid), int(time.time()) + lifetime),
            )

    def regenerate(self, session):
        lifetime = int(current_app.permanent_session_lifetime.total_seconds())
        self._revoke(session.sid, lifetime)
        session.sid = secrets.token_urlsafe(32)
        session.modified = True

    def open_session(self, app, request):
        if not app.secret_key:
            return None
        sid = request.cookies.get(self.get_cookie_name(app), "")
        if _sid_pattern.fullmatch(sid):
            with _database(self.path) as db:
                row = db.execute(
                    "SELECT payload, expires, revoked FROM web_sessions WHERE id=?",
                    (_identifier(sid),),
                ).fetchone()
            if row and not row[2] and row[1] > time.time():
                try:
                    return ServerSession(self._unseal(row[0]), sid)
                except (InvalidToken, ValueError, UnicodeError):
                    app.logger.warning("저장된 세션을 확인할 수 없어 새 세션을 시작합니다.")
                    self._revoke(sid, int(app.permanent_session_lifetime.total_seconds()))
        return ServerSession(sid=secrets.token_urlsafe(32))

    def save_session(self, app, session, response):
        name = self.get_cookie_name(app)
        response.vary.add("Cookie")
        if not session:
            if session.modified:
                self._revoke(session.sid, int(app.permanent_session_lifetime.total_seconds()))
                response.delete_cookie(
                    name, domain=self.get_cookie_domain(app), path=self.get_cookie_path(app),
                    secure=self.get_cookie_secure(app), httponly=self.get_cookie_httponly(app),
                    samesite=self.get_cookie_samesite(app),
                )
            return
        if not session.modified:
            return
        lifetime = int(app.permanent_session_lifetime.total_seconds())
        expires = int(time.time()) + lifetime
        with _database(self.path) as db:
            cursor = db.execute(
                "INSERT INTO web_sessions (id, payload, expires, revoked) VALUES (?, ?, ?, 0) "
                "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, expires=excluded.expires "
                "WHERE web_sessions.revoked=0",
                (_identifier(session.sid), self._seal(dict(session)), expires),
            )
            if cursor.rowcount == 0:
                app.logger.warning("이미 종료된 세션의 저장을 거부했습니다.")
                response.delete_cookie(name, path=self.get_cookie_path(app))
                return
            db.execute("DELETE FROM web_sessions WHERE expires < ?", (int(time.time()),))
        response.set_cookie(
            name, session.sid, max_age=lifetime, httponly=self.get_cookie_httponly(app),
            secure=self.get_cookie_secure(app), samesite=self.get_cookie_samesite(app),
            domain=self.get_cookie_domain(app), path=self.get_cookie_path(app),
        )

    def create_flow(self, kind, value, lifetime=3600):
        flow_id = secrets.token_urlsafe(32)
        now = int(time.time())
        with _database(self.path) as db:
            db.execute("DELETE FROM auth_flows WHERE expires < ?", (now,))
            db.execute(
                "INSERT INTO auth_flows (id, kind, payload, expires) VALUES (?, ?, ?, ?)",
                (_identifier(flow_id), kind, self._seal(value), now + lifetime),
            )
        return flow_id

    def get_flow(self, flow_id, kind, consume=False):
        if not isinstance(flow_id, str) or not _sid_pattern.fullmatch(flow_id):
            return None
        with _database(self.path) as db:
            if consume:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload, expires FROM auth_flows WHERE id=? AND kind=?",
                (_identifier(flow_id), kind),
            ).fetchone()
            if consume and row:
                db.execute("DELETE FROM auth_flows WHERE id=?", (_identifier(flow_id),))
        if not row or row[1] <= time.time():
            return None
        try:
            return self._unseal(row[0])
        except (InvalidToken, ValueError, UnicodeError):
            current_app.logger.warning("저장된 인증 흐름을 확인할 수 없습니다.")
            return None

    def claim_order(self, profile_id, order_number):
        with _database(self.path) as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO order_guards (profile_hash, order_number, created) VALUES (?, ?, ?)",
                (_identifier(profile_id), order_number, int(time.time())),
            )
            return cursor.rowcount == 1

    def release_order(self, profile_id, order_number):
        with _database(self.path) as db:
            db.execute(
                "DELETE FROM order_guards WHERE profile_hash=? AND order_number=?",
                (_identifier(profile_id), order_number),
            )


class SensitiveQueryFilter(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        record.msg = re.sub(
            r"(/auth/(?:callback|confirm|reset-password)|/mypage/change-password)\?[^\s\"']+",
            r"\1?[REDACTED]",
            message,
        )
        record.args = ()
        return True
