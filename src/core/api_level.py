"""
Для кого предназначен экспортный метод — по областям модуля и комментарию.

Экспорт в 1С не значит «можно вызывать»: по стандарту структуры модуля для
чужого кода предназначена только область ПрограммныйИнтерфейс, остальные
экспортные методы — внутренняя кухня подсистемы и меняются без предупреждения.

  api        — ПрограммныйИнтерфейс;
  subsystem  — ПрограммныйИнтерфейс/ДляВызоваИзДругихПодсистем: обработчики и
               методы для других библиотек;
  deprecated — область Устаревшие… или комментарий, начинающийся с «Устарела»;
  internal   — СлужебныйПрограммныйИнтерфейс, СлужебныеПроцедурыИФункции;
  ''         — модуль не размечен областями, неэкспортный метод, модуль формы
               или команды.

Считается по тексту модуля из индекса при выдаче: таблиц и переиндексации
не нужно.
"""

from __future__ import annotations

from .cards import _regions, doc_comment_lines

API = 'api'
SUBSYSTEM = 'subsystem'
DEPRECATED = 'deprecated'
INTERNAL = 'internal'

LABELS = {
    API: 'программный интерфейс',
    SUBSYSTEM: 'для других подсистем',
    DEPRECATED: 'устаревший',
    INTERNAL: 'служебный',
}

# Экспорт в модулях форм и команд — обработчики оповещений, а не интерфейс.
SKIPPED_MODULE_TYPES = ('МодульФормы', 'МодульКоманды')


def _region_level(path: str) -> str:
    """Уровень по пути областей «А/Б». Решает внешняя из распознанных областей:
    вложенные внутри служебной остаются служебными. Сравнение по началу имени —
    в конфигурациях встречаются опечатки («СлужебныйПрограммныйнтерфейс»)."""
    parts = [p.casefold() for p in path.split('/') if p]
    if any(p.startswith(('устаревш', 'deprecated')) for p in parts):
        return DEPRECATED
    for i, part in enumerate(parts):
        if part.startswith(('служебн', 'internal', 'private')):
            return INTERNAL
        if part.startswith(('программн', 'public')):
            inner = parts[i + 1:]
            if any(p.startswith(('служебн', 'internal', 'private')) for p in inner):
                return INTERNAL
            if any(p.startswith(('длявызоваиздругихподсистем', 'forcallsfromothersubsystems')) for p in inner):
                return SUBSYSTEM
            return API
    return ''


class ModuleLevels:
    """Уровни методов одного модуля по его тексту."""

    def __init__(self, text: str | None):
        self._lines = text.splitlines() if text else []
        self._regions = _regions(self._lines)

    def level(self, start_line: int) -> str:
        if not 0 < start_line <= len(self._lines):
            return ''
        level = _region_level(self._regions[start_line - 1])
        if level != DEPRECATED:
            comment = doc_comment_lines(self._lines, start_line)
            if comment and comment[0].strip().casefold().startswith(('устарел', 'deprecated')):
                return DEPRECATED
        return level


def attach_levels(db, rows: list[dict]) -> list[dict]:
    """Поле api_level у строк выдачи (нужны module_id, module_type, start_line,
    is_export). Текст каждого модуля читается один раз."""
    modules: dict[int, ModuleLevels] = {}
    for row in rows:
        if not row.get('is_export') or row.get('module_type') in SKIPPED_MODULE_TYPES:
            row['api_level'] = ''
            continue
        key = row['module_id']
        if key not in modules:
            modules[key] = ModuleLevels(db.read_module_text(key))
        row['api_level'] = modules[key].level(row['start_line'])
    return rows


def level_suffix(row: dict) -> str:
    """Пометка для текстовой выдачи: «  [служебный]» или пусто."""
    label = LABELS.get(row.get('api_level') or '')
    return f'  [{label}]' if label else ''
