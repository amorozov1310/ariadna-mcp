"""Общая очередь переиндексаций на сервер: межпроцессный семафор на flock.

Несколько экземпляров Ариадны на одном хосте (контейнер на клиента) монтируют
один каталог хоста, например ``/srv/ariadna-queue`` → ``/queue``, и задают
``ARIADNA_REINDEX_SLOTS_DIR=/queue``. Одновременно индексируется не больше
``ARIADNA_REINDEX_SLOTS`` проектов (по умолчанию 2), остальные ждут по
очереди — иначе ночные автообновления всех клиентов разом выбирают память
сервера.

Устройство каталога:

- ``slot-0 … slot-<N-1>`` — слоты. Слот занят, пока на файле стоит
  ``flock(LOCK_EX)`` владельца; сам файл не удаляется никогда.
- ``wait/<monotonic-ns>-<hostname>-<project>`` — билеты ожидающих. Билет жив,
  пока его владелец держит на нём flock. Имя начинается с CLOCK_MONOTONIC
  (общий для всех контейнеров одного ядра), поэтому сортировка имён — порядок
  прихода (FIFO).

Свободный слот берёт только самый старый живой билет; позиция в очереди —
число живых билетов старше своего плюс один. Билет, на котором flock не стоит,
— мёртвый (процесс убит, контейнер остановлен): его удаляет любой, кто его
заметил. Убитый процесс освобождает и слот, и билет сам — ядро снимает flock
при закрытии дескрипторов, ничего чистить вручную не нужно.

flock работает только в пределах одного хоста (одного ядра). На Windows
модуля fcntl нет, и без переменной окружения очередь выключена: ``from_env()``
возвращает None, и переиндексация идёт сразу, как раньше (настольная
установка).
"""
from __future__ import annotations

import errno
import os
import re
import socket
import time
from pathlib import Path
from typing import Callable

try:
    import fcntl
except ImportError:          # Windows: очередь не поддерживается
    fcntl = None

ENV_DIR = 'ARIADNA_REINDEX_SLOTS_DIR'
ENV_SLOTS = 'ARIADNA_REINDEX_SLOTS'
DEFAULT_SLOTS = 2
# Как часто ожидающий перепроверяет очередь: переиндексация длится минуты,
# полсекунды простоя освободившегося слота незаметны.
POLL_SEC = 0.5


def from_env() -> 'ReindexSlots | None':
    """Очередь из переменных окружения; None — очередь выключена."""
    directory = os.environ.get(ENV_DIR, '').strip()
    if not directory or fcntl is None:
        return None
    raw = os.environ.get(ENV_SLOTS, '').strip()
    try:
        slots = int(raw) if raw else DEFAULT_SLOTS
    except ValueError:
        raise ValueError(f'{ENV_SLOTS} должно быть целым числом, а не {raw!r}') from None
    return ReindexSlots(directory, slots)


def _try_lock(fd: int) -> bool:
    """Неблокирующий flock(LOCK_EX); False — замок держит кто-то другой.

    flock принадлежит открытому файлу (open file description), а не процессу:
    второй open того же файла в том же процессе тоже получит отказ. Поэтому
    потоки одного сервера соревнуются за слоты так же, как разные контейнеры.
    """
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return False
        raise


def _safe(part: str) -> str:
    """Часть имени билета без разделителей пути и дефисов."""
    return re.sub(r'[^\w.]', '_', part) or '_'


class Slot:
    """Занятый слот. release() — идемпотентно; закрытие дескриптора снимает flock."""

    def __init__(self, fd: int, index: int):
        self._fd = fd
        self.index = index

    def release(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class ReindexSlots:
    def __init__(self, directory: str | os.PathLike, slots: int = DEFAULT_SLOTS,
                 hostname: str | None = None):
        if fcntl is None:
            raise RuntimeError('Очередь переиндексаций требует fcntl.flock (Linux)')
        if slots < 1:
            raise ValueError(f'{ENV_SLOTS} должно быть не меньше 1, а не {slots}')
        self.directory = Path(directory)
        self.slots = slots
        self.hostname = _safe(hostname or socket.gethostname())
        self.wait_dir = self.directory / 'wait'

    def acquire(self, project_id: str,
                on_wait: Callable[[int], None] | None = None) -> Slot:
        """Встать в очередь и дождаться слота.

        on_wait(position) вызывается, пока слот не получен, при каждой смене
        позиции (1 — следующий). Если слот свободен сразу, on_wait не
        вызывается вовсе.
        """
        self.wait_dir.mkdir(parents=True, exist_ok=True)
        ticket_fd, ticket = self._create_ticket(project_id)
        try:
            last_position = None
            while True:
                position = self._position(ticket)
                if position == 1:
                    slot = self._take_free_slot()
                    if slot is not None:
                        return slot
                if position != last_position and on_wait is not None:
                    on_wait(position)
                last_position = position
                time.sleep(POLL_SEC)
        finally:
            # Слот получен (или ожидание прервано) — билет больше не нужен.
            # Сначала удаляем файл, потом снимаем замок: иначе соседи на миг
            # увидели бы его мёртвым и стали бы удалять сами.
            try:
                ticket.unlink()
            except FileNotFoundError:
                pass
            os.close(ticket_fd)

    def _create_ticket(self, project_id: str) -> tuple[int, Path]:
        """Создать билет уже под flock.

        Файл создаётся рядом с wait/ под временным именем, запирается и только
        потом переименовывается в wait/: иначе сосед мог бы застать билет
        между open и flock, счесть мёртвым и удалить.
        """
        name = f'{time.monotonic_ns():020d}-{self.hostname}-{_safe(project_id)}'
        tmp = self.directory / f'.new-{name}-{os.getpid()}-{id(self)}'
        fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            ticket = self.wait_dir / name
            os.rename(tmp, ticket)
        except BaseException:
            os.close(fd)
            tmp.unlink(missing_ok=True)
            raise
        return fd, ticket

    def _position(self, ticket: Path) -> int:
        """Число живых билетов старше своего + 1; мёртвые попутно удаляются."""
        older = 0
        for other in sorted(self.wait_dir.iterdir()):
            if other.name >= ticket.name:
                break
            if self._alive(other):
                older += 1
        return older + 1

    @staticmethod
    def _alive(ticket: Path) -> bool:
        try:
            fd = os.open(ticket, os.O_RDWR)
        except FileNotFoundError:
            return False          # владелец получил слот и убрал билет
        try:
            if not _try_lock(fd):
                return True
            # Замок свободен — владелец умер, не убрав билет. Удаляем, пока
            # держим замок: живой владелец к этому имени уже не вернётся.
            try:
                ticket.unlink()
            except FileNotFoundError:
                pass
            return False
        finally:
            os.close(fd)

    def _take_free_slot(self) -> Slot | None:
        for index in range(self.slots):
            fd = os.open(self.directory / f'slot-{index}', os.O_RDWR | os.O_CREAT, 0o666)
            if _try_lock(fd):
                return Slot(fd, index)
            os.close(fd)
        return None
