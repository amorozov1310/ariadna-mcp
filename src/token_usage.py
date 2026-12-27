"""Сколько и откуда работают по каждому токену MCP: вызовы инструментов, адреса, подключения.

Токен — ключ на предъявителя: один и тот же могут использовать несколько человек, и по
времени последнего входа это не видно. Здесь только счётчики по дням — ни вопросов, ни имён
инструментов, ни самих адресов. Чтобы не считать один адрес дважды после перезапуска, за
текущий день хранятся их отпечатки (HMAC с ключом этого дня); на следующий день они и ключ
стираются.

Ничего не ограничивает: ошибка учёта не должна мешать ответу инструмента.

Что значат числа:
- `calls` — вызовы инструментов;
- `addresses` — разных сетевых адресов за день (ноутбук дома и в офисе — два, офис за одним
  роутером — один);
- `peak_addresses`, `peak_sessions` — сколько адресов и подключений агентов работало
  одновременно, то есть в пределах ACTIVE_SEC. Два окна агента у одного человека — два
  подключения, поэтому одно это число о передаче токена не говорит.
"""

from __future__ import annotations

import atexit
import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path

from .core.fsretry import replace_with_retry

logger = logging.getLogger('ariadna')

FILENAME = 'token_usage.json'
KEEP_DAYS = 90
ACTIVE_SEC = 600          # «одновременно» — вызовы не дальше стольких секунд друг от друга
_PERSIST_SEC = 60
_FIELDS = ('calls', 'addresses', 'peak_addresses', 'peak_sessions')


def client_address(scope) -> str:
    """Адрес клиента запроса. За своим прокси (Caddy, nginx, Docker) сосед — частный адрес,
    тогда берём последний из X-Forwarded-For: его дописал ближайший прокси."""
    peer = (scope.get('client') or ('',))[0] or ''
    try:
        near = ip_address(peer)
    except ValueError:
        return peer
    if near.is_private or near.is_loopback:
        forwarded = [v.decode('latin-1') for k, v in scope.get('headers') or [] if k.lower() == b'x-forwarded-for']
        if forwarded:
            try:
                near = ip_address(forwarded[-1].rsplit(',', 1)[-1].strip())
            except ValueError:
                pass
    near = getattr(near, 'ipv4_mapped', None) or near
    # У IPv6 младшая половина адреса у одного компьютера меняется сама.
    return near.exploded[:19] if near.version == 6 else str(near)


def _session(scope) -> str:
    return next((v.decode('latin-1') for k, v in scope.get('headers') or [] if k.lower() == b'mcp-session-id'), '')


class TokenUsage:
    """Счётчики в `<data_dir>/token_usage.json`; пишет только процесс, которому разрешена запись
    в каталог данных (`writable`)."""

    def __init__(self, data_dir: str | Path, clock: Callable[[], float] = time.time):
        self.path = Path(data_dir) / FILENAME
        self.clock = clock
        self.writable: Callable[[], bool] = lambda: True
        self._lock = threading.Lock()
        self._loaded = False
        self._dirty = False
        self._saved_at = 0.0
        self._days: dict[str, dict[str, dict[str, int]]] = {}      # id токена → день → счётчики
        self._day = ''
        self._key = ''
        self._seen: dict[str, set[str]] = {}                       # отпечатки адресов за текущий день
        self._active: dict[str, tuple[dict[str, float], dict[str, float]]] = {}
        self._registered = False

    # ------------------------------------------------------------ запись
    def record(self, token_id: str, scope) -> None:
        """Учесть один вызов инструмента. Никогда не бросает исключений."""
        try:
            self._record(token_id, client_address(scope), _session(scope))
        except Exception as e:  # noqa: BLE001 — статистика не должна ронять ответ
            logger.debug('Учёт токенов: вызов не учтён (%s)', e)

    def _record(self, token_id: str, address: str, session: str) -> None:
        now = self.clock()
        with self._lock:
            self._load()
            self._roll(now)
            mark = hmac.new(self._key.encode(), address.encode(), hashlib.sha256).hexdigest()[:16]
            day = self._days.setdefault(token_id, {}).setdefault(self._day, dict.fromkeys(_FIELDS, 0))
            seen = self._seen.setdefault(token_id, set())
            seen.add(mark)
            addresses, sessions = self._active.setdefault(token_id, ({}, {}))
            addresses[mark] = now
            sessions[session or mark] = now
            for active in (addresses, sessions):
                for key in [k for k, at in active.items() if now - at > ACTIVE_SEC]:
                    del active[key]
            day['calls'] += 1
            day['addresses'] = max(day['addresses'], len(seen))
            day['peak_addresses'] = max(day['peak_addresses'], len(addresses))
            day['peak_sessions'] = max(day['peak_sessions'], len(sessions))
            self._dirty = True
            if not self._registered:
                self._registered = True
                atexit.register(self.flush)
            if abs(now - self._saved_at) >= _PERSIST_SEC:
                self._save(now)

    def _roll(self, now: float) -> None:
        today = datetime.fromtimestamp(now).date()
        if self._day == today.isoformat():
            return
        self._day, self._key, self._seen, self._active = today.isoformat(), secrets.token_hex(16), {}, {}
        oldest = (today - timedelta(days=KEEP_DAYS)).isoformat()
        for token_id, days in list(self._days.items()):
            for old in [d for d in days if d < oldest]:
                del days[old]
            if not days:
                del self._days[token_id]

    def flush(self) -> None:
        """Дописать несохранённое (остановка процесса)."""
        try:
            with self._lock:
                if self._dirty and self.path.parent.is_dir():
                    self._save(self.clock())
        except Exception as e:  # noqa: BLE001 — остановка процесса не должна спотыкаться о статистику
            logger.debug('Учёт токенов: не дописано при остановке (%s)', e)

    def _save(self, now: float) -> None:
        self._saved_at = now       # и при неудаче: следующая попытка — через минуту, а не на каждом вызове
        if not self.writable():
            return
        content = json.dumps({'day': self._day, 'key': self._key,
                              'seen': {t: sorted(s) for t, s in self._seen.items()}, 'tokens': self._days},
                             ensure_ascii=False).encode('utf-8')
        tmp_name = ''
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=FILENAME + '.', suffix='.tmp', dir=self.path.parent)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content)
            replace_with_retry(tmp_name, self.path)
            tmp_name = ''
            self._dirty = False
        except OSError as e:
            logger.warning('Учёт токенов: не удалось записать %s (%s)', FILENAME, e)
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # ------------------------------------------------------------ чтение
    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            days = {str(t): {date.fromisoformat(d).isoformat(): {f: int(c.get(f) or 0) for f in _FIELDS}
                             for d, c in by_day.items()} for t, by_day in data['tokens'].items()}
            seen = {str(t): set(map(str, s)) for t, s in data['seen'].items()}
            self._days, self._seen, self._day, self._key = days, seen, str(data['day']), str(data['key'])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.warning('Учёт токенов: %s не прочитан (%s) — счёт начат заново', FILENAME, e)

    def summary(self, token_id: str, days: int = 30) -> dict:
        """Сегодня и итог за `days` дней: вызовы — сумма, остальное — наибольшее за день."""
        today = datetime.fromtimestamp(self.clock()).date()
        since = (today - timedelta(days=days - 1)).isoformat()
        with self._lock:
            self._load()
            by_day = {d: dict(c) for d, c in self._days.get(token_id, {}).items() if d >= since}
        total = {f: max((c[f] for c in by_day.values()), default=0) for f in _FIELDS}
        total['calls_max_day'] = total['calls']
        total['calls'] = sum(c['calls'] for c in by_day.values())
        total['active_days'] = len(by_day)
        return {'today': by_day.get(today.isoformat(), dict.fromkeys(_FIELDS, 0)), 'days': days, 'total': total}
