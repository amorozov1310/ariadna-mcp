"""Источники-расширения, которые создаёт робот выгрузки (POST …/sources/<id>/extension),
и список частей проекта (GET /api/projects/<id>/sources)."""

import io
import zipfile

from src.auth import TokenStore
from tests.license_helper import install_team_license
from tests.test_refresh_source import FIXTURES, web  # noqa: F401  (web — фикстура)


def _ext_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for f in (FIXTURES / 'xml_ru').rglob('*'):
            if f.is_file():
                z.write(f, f.relative_to(FIXTURES / 'xml_ru').as_posix())
    return buf.getvalue()


def test_extension_source_is_created_once(web):  # noqa: F811
    pm, client, _ = web
    r = client.post('/api/projects/p1/sources/РасширениеКлиента/extension', data={'label': '  Доработки  отдела '})
    assert r.status_code == 201 and r.json() == {'project_id': 'p1', 'source_id': 'РасширениеКлиента', 'created': True}
    source = next(s for s in pm.get_project('p1').sources if s.id == 'РасширениеКлиента')
    assert source.source_type == 'extension' and source.label == 'Доработки отдела'
    again = client.post('/api/projects/p1/sources/расширениеклиента/extension')
    assert again.status_code == 200 and again.json()['created'] is False
    assert again.json()['source_id'] == 'РасширениеКлиента'
    assert len(pm.get_project('p1').sources) == 2


def test_extension_source_refuses_main_bad_name_and_limit(web, monkeypatch):  # noqa: F811
    pm, client, _ = web
    assert client.post('/api/projects/p1/sources/main/extension').status_code == 409
    assert client.post('/api/projects/p1/sources/bad name/extension').status_code == 400
    assert client.post('/api/projects/нет/sources/x/extension').status_code == 404
    from src.web import routes_update
    monkeypatch.setattr(routes_update, '_MAX_EXTENSION_SOURCES', 1)
    assert client.post('/api/projects/p1/sources/e1/extension').status_code == 201
    r = client.post('/api/projects/p1/sources/e2/extension')
    assert r.status_code == 409 and 'предел' in r.json()['detail']


def test_new_extension_source_takes_first_full_upload(web):  # noqa: F811
    pm, client, _ = web
    client.post('/api/projects/p1/sources/ext1/extension')
    r = client.post('/api/projects/p1/sources/ext1/refresh', data={'wait': '1', 'timeout': '60'},
                    files={'xml_archive': ('ext.zip', _ext_zip(), 'application/zip')})
    assert r.status_code == 200 and r.json()['status'] == 'ready', r.text
    listing = client.get('/api/projects/p1/sources').json()
    by_id = {s['id']: s for s in listing['sources']}
    assert by_id['main']['source_type'] == 'main' and by_id['ext1']['source_type'] == 'extension'
    assert by_id['ext1']['modules'] > 0 and by_id['ext1']['objects'] > 0 and by_id['ext1']['has_dump']
    assert by_id['main']['modules'] > 0 and by_id['ext1']['indexed_at']


def test_project_token_may_create_extension_only_in_own_project(web, monkeypatch):  # noqa: F811
    pm, client, _ = web
    pm.create_project('p2', 'p2')
    install_team_license(monkeypatch, pm.data_dir)
    store = TokenStore(pm.data_dir)
    store.create('Админ', 'admin')
    _, robot = store.create('Робот p1', 'user', projects=['p1'])
    auth = {'Authorization': f'Bearer {robot}'}
    assert client.post('/api/projects/p1/sources/ext1/extension').status_code == 401
    assert client.post('/api/projects/p1/sources/ext1/extension', headers=auth).status_code == 201
    assert client.get('/api/projects/p1/sources', headers=auth).status_code == 200
    assert client.post('/api/projects/p2/sources/ext1/extension', headers=auth).status_code in (403, 404)
    assert client.get('/api/projects/p2/sources', headers=auth).status_code in (403, 404)
    # Основная часть и прочие источники через Web UI — по-прежнему только admin.
    assert client.post('/api/projects/p1/sources', headers=auth,
                       data={'source_id': 'x', 'label': 'x', 'source_type': 'main'}).status_code == 403
    assert client.post('/api/projects/p1/sources/ext1/delete', headers=auth).status_code == 403


class _RecordingAriadna:
    """Ариадна для робота: запоминает запросы; манифеста нет — полная передача."""

    def __init__(self, ensure_status=201):
        import http.server
        import threading
        import urllib.parse
        calls = self.calls = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _json(self, data, status=200):
                import json
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._json({'detail': 'нет'}, 404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                path = urllib.parse.unquote(self.path)
                calls.append((path, body))
                if path.endswith('/extension'):
                    self._json({'created': ensure_status == 201}, ensure_status)
                elif path.endswith('/extensions/prune'):
                    self._json({'removed': [{'id': 'Старое', 'label': 'Старое расширение'}]})
                else:
                    self._json({'status': 'ready', 'duration_sec': 1,
                                'index': {'total_modules': 1, 'total_procedures': 1}})

        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def _dump_with_extensions(tmp_path, misplaced=False):
    dump = tmp_path / 'dump'
    (dump / 'config').mkdir(parents=True)
    (dump / 'config' / 'Configuration.xml').write_text('<x/>', encoding='utf-8')
    items = [('РасширениеКлиента', 'Доработки &amp; отчёты'), ('TeseyShell', 'Тесей')]
    # Расширение Тесея по ошибке загружено в чужое расширение базы: папка — его имя, внутри — TeseyShell.
    if misplaced: items.append(('ЧужоеИсправление', 'Тесей'))
    for folder, synonym in items:
        name = 'TeseyShell' if folder == 'ЧужоеИсправление' else folder
        ext = dump / 'ext-all' / folder
        (ext / 'CommonModules').mkdir(parents=True)
        (ext / 'Configuration.xml').write_text(
            '<MetaDataObject xmlns:v8="v8"><Configuration><Properties><Name>' + name + '</Name><Synonym><v8:item>'
            '<v8:lang>ru</v8:lang><v8:content>' + synonym + '</v8:content></v8:item></Synonym></Properties>'
            '<ChildObjects><Synonym><v8:item><v8:lang>ru</v8:lang><v8:content>не то</v8:content></v8:item>'
            '</Synonym></ChildObjects></Configuration></MetaDataObject>', encoding='utf-8')
    return dump


def _run_ps_robot(server, dump, *extra):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if os.name != 'nt' or shutil.which('powershell.exe') is None or shutil.which('curl.exe') is None:
        pytest.skip('нужны Windows PowerShell и curl.exe')
    script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.ps1'
    proc = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
                           '-SkipDump', '-FullTransfer', '-SkipPlatformHelp', '-DumpDir', str(dump),
                           '-AriadnaUrl', server.url, '-Project', 'p', '-TimeoutMinutes', '2', *extra],
                          capture_output=True, timeout=300)
    # Консоль PowerShell — в кодировке OEM; журнал робота — UTF-8.
    log = ''.join(f.read_text(encoding='utf-8-sig') for f in sorted((dump / 'logs').glob('update_*.log')))
    return proc, log + proc.stderr.decode('utf-8', 'replace')


def test_powershell_robot_sends_all_extensions_except_tesey(tmp_path):
    server = _RecordingAriadna()
    try:
        proc, out = _run_ps_robot(server, _dump_with_extensions(tmp_path))
    finally:
        server.close()
    assert proc.returncode == 0, out
    paths = [p for p, _ in server.calls]
    assert paths == ['/api/projects/p/sources/main/refresh',
                     '/api/projects/p/sources/РасширениеКлиента/extension',
                     '/api/projects/p/sources/РасширениеКлиента/refresh',
                     '/api/projects/p/extensions/prune'], out
    label = server.calls[1][1]
    keep = server.calls[3][1]
    assert 'РасширениеКлиента'.encode() in keep and b'TeseyShell' not in keep
    assert 'Старое расширение' in out
    assert 'Доработки & отчёты'.encode() in label and 'не то'.encode() not in label
    assert 'TeseyShell' in out and 'пропущено' in out


def test_powershell_robot_skips_extension_when_source_unavailable(tmp_path):
    server = _RecordingAriadna(ensure_status=403)
    try:
        proc, out = _run_ps_robot(server, _dump_with_extensions(tmp_path))
    finally:
        server.close()
    assert proc.returncode == 0, out
    assert [p for p, _ in server.calls if p.endswith('/refresh')] == ['/api/projects/p/sources/main/refresh']
    assert 'ПРЕДУПРЕЖДЕНИЕ' in out


def test_powershell_robot_no_extensions_flag(tmp_path):
    server = _RecordingAriadna()
    try:
        proc, out = _run_ps_robot(server, _dump_with_extensions(tmp_path), '-NoExtensions')
    finally:
        server.close()
    assert proc.returncode == 0, out
    assert [p for p, _ in server.calls] == ['/api/projects/p/sources/main/refresh']


def test_bash_robot_sends_all_extensions_except_tesey(tmp_path):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if os.name == 'nt' or shutil.which('bash') is None or shutil.which('curl') is None:
        pytest.skip('нужны bash и curl (POSIX)')
    server = _RecordingAriadna()
    dump = _dump_with_extensions(tmp_path)
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'
        proc = subprocess.run(['bash', str(script), '--skip-dump', '--full', '--skip-platform-help',
                               '--dump-dir', str(dump), '--ariadna-url', server.url, '--project', 'p',
                               '--timeout-minutes', '2'], capture_output=True, text=True, timeout=300)
    finally:
        server.close()
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert [p for p, _ in server.calls] == ['/api/projects/p/sources/main/refresh',
                                           '/api/projects/p/sources/РасширениеКлиента/extension',
                                           '/api/projects/p/sources/РасширениеКлиента/refresh',
                                           '/api/projects/p/extensions/prune'], out
    assert 'Доработки & отчёты'.encode() in server.calls[1][1]
    assert b'TeseyShell' not in server.calls[3][1] and 'Старое расширение' in out
    assert 'TeseyShell' in out and 'пропущено' in out


LONG_EXT = 'zerОценочныеОбязательстваПоСотрудникам'


def _expected_source_id(name):
    import hashlib
    raw = name.encode('utf-8')
    if len(raw) <= 64:
        return name
    prefix = ''
    for c in name:
        if len((prefix + c).encode('utf-8')) > 57:
            break
        prefix += c
    return prefix + '_' + hashlib.sha256(raw).hexdigest()[:6]


def _dump_with_long_extension(tmp_path):
    dump = tmp_path / 'dump'
    (dump / 'config').mkdir(parents=True)
    (dump / 'config' / 'Configuration.xml').write_text('<x/>', encoding='utf-8')
    ext = dump / 'ext-all' / LONG_EXT
    ext.mkdir(parents=True)
    (ext / 'Configuration.xml').write_text('<MetaDataObject><Configuration><Properties><Name>' + LONG_EXT
                                           + '</Name><Synonym/></Properties></Configuration></MetaDataObject>',
                                           encoding='utf-8')
    return dump


def _check_long(server, out):
    sid = _expected_source_id(LONG_EXT)
    assert len(sid.encode('utf-8')) <= 64 and sid != LONG_EXT
    assert [p for p, _ in server.calls] == ['/api/projects/p/sources/main/refresh',
                                           f'/api/projects/p/sources/{sid}/extension',
                                           f'/api/projects/p/sources/{sid}/refresh',
                                           '/api/projects/p/extensions/prune'], out
    assert LONG_EXT.encode() in server.calls[1][1]
    assert sid.encode() in server.calls[3][1]            # в списке базы — тот же идентификатор       # подпись — полное имя расширения


def test_long_extension_name_gets_valid_source_id():
    from src.core.project_manager import _validate_source_id
    sid = _expected_source_id(LONG_EXT)
    _validate_source_id(sid)
    assert _expected_source_id('Короткое') == 'Короткое'


def test_powershell_robot_shortens_long_extension_name(tmp_path):
    server = _RecordingAriadna()
    try:
        proc, out = _run_ps_robot(server, _dump_with_long_extension(tmp_path))
    finally:
        server.close()
    assert proc.returncode == 0, out
    _check_long(server, out)


def test_bash_robot_shortens_long_extension_name(tmp_path):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if os.name == 'nt' or shutil.which('bash') is None or shutil.which('curl') is None \
            or shutil.which('python3') is None:
        pytest.skip('нужны bash, curl и python3 (POSIX)')
    server = _RecordingAriadna()
    dump = _dump_with_long_extension(tmp_path)
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'
        proc = subprocess.run(['bash', str(script), '--skip-dump', '--full', '--skip-platform-help',
                               '--dump-dir', str(dump), '--ariadna-url', server.url, '--project', 'p',
                               '--timeout-minutes', '2'], capture_output=True, text=True, timeout=300)
    finally:
        server.close()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    _check_long(server, proc.stdout)


def _run_bash_robot(url, dump, *extra):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if os.name == 'nt' or shutil.which('bash') is None or shutil.which('curl') is None:
        pytest.skip('нужны bash и curl (POSIX)')
    script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'
    return subprocess.run(['bash', str(script), '--skip-dump', '--full', '--skip-platform-help',
                           '--dump-dir', str(dump), '--ariadna-url', url, '--project', 'p',
                           '--timeout-minutes', '1', *extra], capture_output=True, text=True, timeout=300)


def test_powershell_robot_logs_user_steps_in_plain_mode(tmp_path):
    """Без окна консоли (вывод перенаправлен — как у Планировщика) робот пишет простые
    строки без рамок и индикатора, а в журнале — понятные шаги для установщика."""
    server = _RecordingAriadna()
    try:
        proc, out = _run_ps_robot(server, _dump_with_extensions(tmp_path))
    finally:
        server.close()
    assert proc.returncode == 0, out
    assert '[шаг] Основная конфигурация: отправка изменений в Ариадну' in out
    assert '[ход] Основная конфигурация: упаковка файлов' in out and '[ход] Основная конфигурация: передача 1 КБ и индексация' in out
    assert '[готово] Расширение «РасширениеКлиента»: передано и проиндексировано' in out
    assert b'\x1b' not in proc.stdout and proc.stdout.strip()[:2].isdigit()


def test_powershell_robot_failure_has_one_clear_phrase(tmp_path):
    """Нет связи с Ариадной: код 2, в журнале — техническая причина и одна понятная фраза."""
    import socket

    class _Closed:
        def __init__(self):
            with socket.socket() as s:
                s.bind(('127.0.0.1', 0))
                self.url = f'http://127.0.0.1:{s.getsockname()[1]}'

    proc, out = _run_ps_robot(_Closed(), _dump_with_extensions(tmp_path), '-NoExtensions')
    assert proc.returncode == 2, out
    assert 'ОШИБКА: ' in out
    assert '[ошибка] Не удалось передать изменения в Ариадну.' in out


def test_bash_robot_prints_plain_steps_without_terminal(tmp_path):
    server = _RecordingAriadna()
    try:
        proc = _run_bash_robot(server.url, _dump_with_extensions(tmp_path))
    finally:
        server.close()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert '[шаг] Основная конфигурация: отправка изменений в Ариадну' in proc.stdout
    assert '[ход] Основная конфигурация: упаковка файлов' in proc.stdout
    assert '[готово] Расширение «РасширениеКлиента»: передано и проиндексировано' in proc.stdout
    assert '\x1b' not in proc.stdout and '╭' not in proc.stdout


def test_bash_robot_failure_has_one_clear_phrase(tmp_path):
    import socket
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        url = f'http://127.0.0.1:{s.getsockname()[1]}'
    proc = _run_bash_robot(url, _dump_with_extensions(tmp_path), '--no-extensions')
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert '[ошибка] Не удалось передать изменения в Ариадну.' in proc.stdout


def test_robot_logo_is_one_replaceable_function():
    """Логотип НИТИ — одна функция в каждом роботе: заменяется в одном месте."""
    from pathlib import Path
    root = Path(__file__).parent.parent / 'scripts'
    ps = (root / 'update_from_infobase.ps1').read_text(encoding='utf-8-sig')
    sh = (root / 'update_from_infobase.sh').read_text(encoding='utf-8')
    assert ps.count('function Get-NitiLogo') == 1 and sh.count('niti_logo() {') == 1
    # «niti» с квадратом (база 1С) и кружком (ИИ); в старом окне консоли — [] и o.
    for text in (ps, sh):
        assert "'  niti_'" in text and '□ · · · ○' in text
    assert '[] · · · o' in ps and '[] . . . o' in sh


_EXT_CONFIGURATION = '''<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses" xmlns:v8="http://v8.1c.ru/8.1/data/core" version="2.20">
\t<Configuration uuid="00000000-0000-4000-8000-000000000001">
\t\t<Properties>
\t\t\t<ObjectBelonging>Adopted</ObjectBelonging>
\t\t\t<Name>{name}</Name>
\t\t\t<Synonym><v8:item><v8:lang>ru</v8:lang><v8:content>Доработки отдела</v8:content></v8:item></Synonym>
\t\t\t{purpose}
\t\t\t<NamePrefix>Дор_</NamePrefix>
\t\t</Properties>
\t\t<ChildObjects/>
\t</Configuration>
</MetaDataObject>
'''


def _ext_zip_named(name: str, purpose: bool = True, nested: bool = False) -> bytes:
    buf = io.BytesIO()
    prefix = 'Выгрузка/' if nested else ''
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for f in (FIXTURES / 'xml_ru_ext').rglob('*'):
            if f.is_file():
                z.write(f, prefix + f.relative_to(FIXTURES / 'xml_ru_ext').as_posix())
        text = _EXT_CONFIGURATION.format(
            name=name, purpose='<ConfigurationExtensionPurpose>Customization</ConfigurationExtensionPurpose>'
            if purpose else '')
        z.writestr(prefix + 'Configuration.xml', text.encode('utf-8'))
    return buf.getvalue()


def test_refresh_and_manifest_find_source_regardless_of_case(web):  # noqa: F811
    pm, client, _ = web
    # добавлено вручную в другом регистре — робот обновляет своим именем
    client.post('/api/projects/p1/sources/доработки_отдела/extension')
    r = client.post('/api/projects/p1/sources/Доработки_Отдела/refresh', data={'wait': '1', 'timeout': '60'},
                    files={'xml_archive': ('ext.zip', _ext_zip(), 'application/zip')})
    assert r.status_code == 200 and r.json()['source_id'] == 'доработки_отдела', r.text
    assert client.get('/api/projects/p1/sources/ДОРАБОТКИ_ОТДЕЛА/manifest').status_code == 200
    assert client.post('/api/projects/p1/sources/нет/refresh').status_code == 404
    assert len(pm.get_project('p1').sources) == 2


def test_extension_from_archive_takes_name_from_configuration(web):  # noqa: F811
    pm, client, _ = web
    r = client.post('/api/projects/p1/extensions', data={'wait': '1', 'timeout': '60'},
                    files={'xml_archive': ('ext.zip', _ext_zip_named('Доработки_Отдела'), 'application/zip')})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['source_id'] == 'Доработки_Отдела' and body['name'] == 'Доработки_Отдела' and body['created'] is True
    source = next(s for s in pm.get_project('p1').sources if s.id == 'Доработки_Отдела')
    assert source.source_type == 'extension' and source.label == 'Доработки отдела'
    by_id = {s['id']: s for s in client.get('/api/projects/p1/sources').json()['sources']}
    assert by_id['Доработки_Отдела']['has_dump'] and by_id['Доработки_Отдела']['modules'] > 0
    # повторно и созданное роботом в другом регистре — тот же источник, не новый
    again = client.post('/api/projects/p1/extensions', data={'wait': '1', 'timeout': '60'},
                        files={'xml_archive': ('ext.zip', _ext_zip_named('доработки_отдела'), 'application/zip')})
    assert again.status_code == 200 and again.json()['created'] is False
    assert again.json()['source_id'] == 'Доработки_Отдела' and len(pm.get_project('p1').sources) == 2


def test_extension_from_archive_rejects_main_config_and_wrong_layout(web):  # noqa: F811
    pm, client, _ = web
    r = client.post('/api/projects/p1/extensions',
                    files={'xml_archive': ('ext.zip', _ext_zip_named('Демо', purpose=False), 'application/zip')})
    assert r.status_code == 400 and 'основная конфигурация' in r.json()['detail']
    r = client.post('/api/projects/p1/extensions',
                    files={'xml_archive': ('ext.zip', _ext_zip_named('Доп', nested=True), 'application/zip')})
    assert r.status_code == 400 and 'Configuration.xml' in r.json()['detail']
    r = client.post('/api/projects/p1/extensions', files={'xml_archive': ('ext.zip', b'not a zip', 'application/zip')})
    assert r.status_code == 400
    assert client.post('/api/projects/нет/extensions',
                       files={'xml_archive': ('ext.zip', _ext_zip_named('Доп'), 'application/zip')}).status_code == 404
    assert len(pm.get_project('p1').sources) == 1


def test_extension_source_id_rule_matches_robot():
    from src.web.routes_update import extension_source_id
    assert extension_source_id('Доработки_Отдела') == 'Доработки_Отдела'
    exact = 'Я' * 32                                    # ровно 64 байта
    assert extension_source_id(exact) == exact
    long = exact + 'a'
    sid = extension_source_id(long)
    assert sid != long and len(sid.encode('utf-8')) <= 64 and sid == 'Я' * 28 + '_' + sid[-6:]


def test_powershell_robot_skips_tesey_loaded_into_other_extension(tmp_path):
    server = _RecordingAriadna()
    try:
        proc, out = _run_ps_robot(server, _dump_with_extensions(tmp_path, misplaced=True))
    finally:
        server.close()
    assert proc.returncode == 0, out
    assert not any('ЧужоеИсправление' in p for p, _ in server.calls), out
    assert 'ЧужоеИсправление' in out and 'пропущено' in out


def test_bash_robot_skips_tesey_loaded_into_other_extension(tmp_path):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if os.name == 'nt' or shutil.which('bash') is None or shutil.which('curl') is None:
        pytest.skip('нужны bash и curl (POSIX)')
    server = _RecordingAriadna()
    dump = _dump_with_extensions(tmp_path, misplaced=True)
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'
        proc = subprocess.run(['bash', str(script), '--skip-dump', '--full', '--skip-platform-help',
                               '--dump-dir', str(dump), '--ariadna-url', server.url, '--project', 'p',
                               '--timeout-minutes', '2'], capture_output=True, text=True, timeout=300)
    finally:
        server.close()
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert not any('ЧужоеИсправление' in p for p, _ in server.calls), out


def test_prune_removes_extensions_missing_from_base(web):  # noqa: F811
    """Расширения, которых нет в списке базы, удаляются; основная конфигурация — никогда;
    пустой список при имеющихся расширениях — отказ (похоже на сбой выгрузки)."""
    pm, client, _ = web
    for sid in ('ЕстьВБазе', 'Удалённое'):
        assert client.post(f'/api/projects/p1/sources/{sid}/extension').status_code == 201
    assert client.post('/api/projects/p1/extensions/prune', data={'keep': ''}).status_code == 409
    r = client.post('/api/projects/p1/extensions/prune', data={'keep': 'ЕстьВБазе, main'})
    assert r.status_code == 200 and [x['id'] for x in r.json()['removed']] == ['Удалённое'], r.text
    assert {s.id for s in pm.get_project('p1').sources} == {'main', 'ЕстьВБазе'}
    again = client.post('/api/projects/p1/extensions/prune', data={'keep': 'ЕстьВБазе'})
    assert again.status_code == 200 and again.json()['removed'] == []
    assert client.post('/api/projects/нет/extensions/prune', data={'keep': 'x'}).status_code == 404
