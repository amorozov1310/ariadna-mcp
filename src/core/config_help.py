"""
Встроенная справка конфигурации (Ext/Help объектов и их форм): поиск вопросом
пользователя и чтение страницы целиком — инструмент config_help.

В отличие от search_metadata (находит объект, справка — лишь одна из подсказок),
здесь ищется сам текст: как заполнить, где включить, что значит поле. Две трети
справки крупной конфигурации лежат у форм, поэтому страницы форм — наравне с объектами.
"""

from __future__ import annotations

import sqlite3

from .cards import _WORD, QUERY_STOPWORDS, ROOT_LEN, query_stems

POOL = 200                  # кандидатов до отсева повторов
TITLE_WEIGHT = 5.0          # заголовок страницы важнее текста
TITLE_CHARS = 200
OBSOLETE_PREFIX = 'удалить'  # «УдалитьХ» — объекты, оставленные разработчиком ради старых данных
FORM_WORDS = ('форма', 'form')

NO_PAGES = ('В индексе проекта нет встроенной справки. Либо выгрузка сделана без неё, либо проект '
            'не переиндексировали после обновления Ариадны: запустите reindex.')


def fold(text: str) -> str:
    """«ё» → «е»: в справке пишут по-разному, а токенизатор FTS их не сводит."""
    return text.replace('ё', 'е').replace('Ё', 'Е')


def page_title(text: str) -> str:
    """Первая содержательная строка: в начале страниц встречается мусор в один-два символа."""
    lines = text.split('\n')
    return next((ln for ln in lines if len(ln) > 3), lines[0])[:TITLE_CHARS]


def save_pages(conn, object_id: int, obj) -> None:
    """Страницы объекта заново: своя (form = '') и по одной на форму со справкой."""
    conn.execute("DELETE FROM help_pages WHERE object_id=?", (object_id,))
    for form, text in [('', obj.help_text)] + [(f.name, f.help_text) for f in obj.forms]:
        if text:
            page_id = conn.execute("INSERT INTO help_pages (object_id, form) VALUES (?, ?)",
                                   (object_id, form)).lastrowid
            text = fold(text)
            conn.execute("INSERT INTO help_pages_fts (rowid, title, text) VALUES (?, ?, ?)",
                         (page_id, page_title(text), text))


def _word_groups(query: str) -> list[list[str]]:
    """Слова вопроса, каждое — своими основами; служебные («как», «где») отброшены."""
    words = list(dict.fromkeys(_WORD.findall(fold(query).lower())))
    words = [w for w in words if len(w) >= 3] or words
    words = [w for w in words if w not in QUERY_STOPWORDS] or words
    return [query_stems(w) or [w] for w in words]


def _any(terms) -> str:
    return '(' + ' OR '.join(f'"{t}"*' for t in dict.fromkeys(terms)) + ')'


_COLUMNS = """p.id, p.form, m.full_name, m.synonym, m.source_id, m.name_cf, f.title"""
_FROM = """FROM help_pages_fts f JOIN help_pages p ON p.id = f.rowid
           JOIN metadata_objects m ON m.id = p.object_id"""


def _location(row) -> str:
    return row['full_name'] + (f".Форма.{row['form']}" if row['form'] else '')


def has_pages(conn) -> bool:
    try:
        return conn.execute("SELECT 1 FROM help_pages LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError as e:
        if 'no such table' in str(e):       # индекс построен до появления таблицы
            return False
        raise


def search_pages(conn, fts_rows, query: str, source_id: str | None, limit: int, offset: int):
    """(страницы, по всем ли словам вопроса найдена первая). Сначала страницы, где есть каждое
    слово вопроса, за ними — похожие по отдельным словам."""
    groups = _word_groups(query)
    if not groups:
        return [], True
    where, params = (' AND m.source_id = ?', [source_id]) if source_id else ('', [])
    matches = [' AND '.join(_any(g) for g in groups)]
    if len(groups) > 1:
        matches.append(_any(t[:ROOT_LEN] for g in groups for t in g))
    found, seen, texts, exact = [], set(), set(), 0
    for i, match in enumerate(matches):
        rows = fts_rows(conn, f"""
            SELECT {_COLUMNS}, f.text, snippet(help_pages_fts, 1, '', '', '…', 40) AS snip
            {_FROM} WHERE help_pages_fts MATCH ?{where}
            ORDER BY bm25(help_pages_fts, {TITLE_WEIGHT}, 1.0), p.id LIMIT ?""", [match] + params + [POOL])
        for r in sorted(rows, key=lambda r: r['name_cf'].startswith(OBSOLETE_PREFIX)):
            # Одну страницу часто повторяют у списка и элемента — показываем первую.
            if r['id'] in seen or (r['source_id'], r['text']) in texts:
                continue
            seen.add(r['id'])
            texts.add((r['source_id'], r['text']))
            found.append({'location': _location(r), 'title': r['title'], 'snippet': r['snip'],
                          'source_id': r['source_id']})
        if i == 0:
            exact = len(found)
    return found[offset:offset + limit], bool(exact)


def read_pages(conn, name: str, source_id: str | None, canonical_kind) -> dict | None:
    """Страница по точному имени: «Документ.X» или «Документ.X.Форма.Y» (виды — RU или EN).
    У объекта без своей страницы — только список страниц его форм."""
    parts = [p.strip() for p in name.strip().split('.')]
    if len(parts) < 2 or not all(parts) or any(' ' in p for p in parts):
        return None
    parts[0] = canonical_kind(parts[0])
    form = ''
    if len(parts) >= 4 and parts[-2].casefold() in FORM_WORDS:
        form, parts = parts[-1], parts[:-2]
    where, params = (' AND m.source_id = ?', [source_id]) if source_id else ('', [])
    rows = conn.execute(f"""SELECT {_COLUMNS}, f.text {_FROM} LEFT JOIN sources s ON s.id = m.source_id
                            WHERE m.full_name_cf = ?{where}
                            ORDER BY CASE s.source_type WHEN 'main' THEN 0 ELSE 1 END, p.form, p.id""",
                        ['.'.join(parts).casefold()] + params).fetchall()
    page = next((r for r in rows if r['form'].casefold() == form.casefold()), None)
    if not rows or (form and page is None):
        return None
    return {'location': _location(page) if page else rows[0]['full_name'],
            'text': page['text'] if page else '', 'source_id': (page or rows[0])['source_id'],
            'others': [f"{_location(r)} — {r['title']}" for r in rows if r is not page]}


def format_page(page: dict) -> str:
    lines = [f"Справка: {page['location']}  @{page.get('source_label') or page['source_id']}"]
    lines.append(page['text'] or 'У самого объекта справки нет.')
    if page['others']:
        lines += ['', 'Другие страницы этого объекта:'] + [f'  {o}' for o in page['others']]
    return '\n'.join(lines)


def format_found(rows: list[dict], exact: bool, start_index: int) -> str:
    lines = [] if exact else ['Страниц, где есть все слова вопроса, нет. Ниже — похожие по отдельным словам: '
                              'они могут быть не о том.']
    for i, r in enumerate(rows, start_index):
        lines.append(f"{i}. {r['location']} — {r['title']}  @{r.get('source_label') or r['source_id']}")
        lines.append('   ' + ' '.join(r['snippet'].split()))
    lines.append('(страница целиком — config_help с её именем в query)')
    return '\n'.join(lines)
