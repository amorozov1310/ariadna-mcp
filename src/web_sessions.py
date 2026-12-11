"""Вход в Web UI по одноразовой ссылке от внешнего сервиса (кабинет клиента SaaS).

Кабинет — администратор сервера — просит ссылку для токена пользователя
(`POST /api/admin/v1/tokens/<id>/web-login`) и отправляет туда браузер.
Ариадна меняет одноразовый билет (живёт минуту) на сессию в cookie: подпись
HMAC ключом из `<data_dir>/.web-session.key`, срок — часы. Значение токена
кабинет не знает и не передаёт. Сессия действует, пока жив сам токен:
отзыв токена закрывает и все его сессии.

Без вызова этого API ничего не меняется: ключ создаётся при первой ссылке,
вход по токену работает как раньше.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from pathlib import Path

KEY_FILE = '.web-session.key'
SESSION_PREFIX = 'ws1.'
TICKET_TTL = 60
SESSION_TTL = 12 * 3600


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class WebSessions:
    def __init__(self, data_dir: str | Path, clock=time.time):
        self.key_path = Path(data_dir) / KEY_FILE
        self.clock = clock
        self._key: bytes | None = None
        self._used: dict[str, float] = {}          # одноразовость билетов: nonce -> срок
        self._lock = threading.Lock()

    # ------------------------------------------------------------ ключ
    def _load(self, create: bool) -> bytes | None:
        if self._key is not None:
            return self._key
        try:
            raw = self.key_path.read_text(encoding='ascii').strip()
            if len(raw) >= 64:
                self._key = bytes.fromhex(raw)
                return self._key
        except (OSError, ValueError):
            pass
        if not create:
            return None
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(secrets.token_hex(32))
        self._key = None
        return self._load(create=False)

    def _sign(self, key: bytes, kind: str, body: str) -> str:
        return _b64(hmac.new(key, f'{kind}:{body}'.encode('utf-8'), hashlib.sha256).digest())

    # ------------------------------------------------------------ билет
    def ticket(self, token_id: str, ttl: int = TICKET_TTL) -> str:
        key = self._load(create=True)
        body = _b64(f'{token_id}|{int(self.clock()) + ttl}|{secrets.token_hex(12)}'.encode('utf-8'))
        return f'{body}.{self._sign(key, "ticket", body)}'

    def redeem(self, ticket: str) -> str | None:
        """id токена из билета или None: подпись, срок, одноразовость."""
        key = self._load(create=False)
        if key is None or not ticket or ticket.count('.') != 1 or len(ticket) > 512:
            return None
        body, sig = ticket.split('.')
        if not hmac.compare_digest(sig, self._sign(key, 'ticket', body)):
            return None
        try:
            token_id, expires, nonce = _unb64(body).decode('utf-8').split('|')
            expires_at = int(expires)
        except (ValueError, UnicodeDecodeError):
            return None
        now = self.clock()
        if expires_at < now:
            return None
        with self._lock:
            for old in [n for n, until in self._used.items() if until < now]:
                del self._used[old]
            if nonce in self._used:
                return None
            self._used[nonce] = expires_at
        return token_id

    # ------------------------------------------------------------ сессия
    def session(self, token_id: str, ttl: int = SESSION_TTL) -> str:
        key = self._load(create=True)
        body = _b64(f'{token_id}|{int(self.clock()) + ttl}'.encode('utf-8'))
        return f'{SESSION_PREFIX}{body}.{self._sign(key, "session", body)}'

    def session_token_id(self, value: str) -> str | None:
        if not value or not value.startswith(SESSION_PREFIX) or len(value) > 512:
            return None
        key = self._load(create=False)
        rest = value[len(SESSION_PREFIX):]
        if key is None or rest.count('.') != 1:
            return None
        body, sig = rest.split('.')
        if not hmac.compare_digest(sig, self._sign(key, 'session', body)):
            return None
        try:
            token_id, expires = _unb64(body).decode('utf-8').split('|')
            if int(expires) < self.clock():
                return None
        except (ValueError, UnicodeDecodeError):
            return None
        return token_id
