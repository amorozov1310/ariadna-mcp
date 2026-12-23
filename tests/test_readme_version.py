"""README называет текущую версию — она совпадает с src/VERSION (выпуск обновляет оба)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_readme_status_names_current_version():
    version = (ROOT / 'src' / 'VERSION').read_text(encoding='utf-8').strip()
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    assert f'Текущая версия — {version}' in readme
