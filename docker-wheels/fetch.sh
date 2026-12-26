#!/bin/sh
# Колёса для офлайн-сборки образа. Список зависимостей — из pyproject.toml
# (scripts/docker_requirements.py), поэтому монтируется корень репозитория:
#
#   docker run --rm -v "$PWD:/repo" -w /repo python:3.12-slim sh docker-wheels/fetch.sh
#
# На Windows — из PowerShell с полным путём (-v D:\путь\до\ariadna:/repo):
# Git Bash искажает пути в -v.
#
# Колёса скачиваются во временный каталог и заменяют содержимое
# docker-wheels/ только после успешной загрузки всего набора: старые версии
# удаляются, а при сбое сети прежний набор остаётся на месте.
set -e
cd "$(dirname "$0")/.."

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/wheels"

python scripts/docker_requirements.py download > "$tmp/download.txt"
python scripts/docker_requirements.py git > "$tmp/git.txt"

pip download --dest "$tmp/wheels" --quiet --retries 5 --timeout 120 -r "$tmp/download.txt"

# Зависимости по прямой ссылке (git+https://…) — собрать колесо без зависимостей.
if [ -s "$tmp/git.txt" ]; then
  apt-get update -qq >/dev/null
  apt-get install -y -qq git >/dev/null
  while read -r url; do
    pip wheel --no-deps -w "$tmp/wheels" --quiet "$url"
  done < "$tmp/git.txt"
fi

# bsl-analyzer для check_code: один файл, лицензия MIT; версия и сумма закреплены.
# Обновляете версию — замените сумму (checksums.txt выпуска) и прогоните tests/test_code_check.py.
BSL_VERSION=v0.4.10
BSL_SHA256=789bfac5b95db88534fc136672270119d04d1dd65cd3af65a61de9a2b7792bc3
if [ "$(uname -m)" = x86_64 ]; then
  python - "$tmp/wheels" "$BSL_VERSION" "$BSL_SHA256" <<'PY'
import hashlib, sys, time, urllib.request
target, version, expected = sys.argv[1:]
repo = 'itrous/bsl-analyzer'
def get(url, attempts=5):
    # GitHub временами отвечает 503 — повторяем с паузой, как pip выше.
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=300) as response:
                return response.read()
        except OSError as exc:
            code = getattr(exc, 'code', None)
            if attempt == attempts or (code is not None and code < 500 and code != 429):
                raise
            time.sleep(3 * attempt)
data = get(f'https://github.com/{repo}/releases/download/{version}/bsl-analyzer-app-linux-amd64')
if hashlib.sha256(data).hexdigest() != expected:
    sys.exit('bsl-analyzer: контрольная сумма не совпала')
open(f'{target}/bsl-analyzer', 'wb').write(data)
for name in ('LICENSE-MIT', 'NOTICE'):
    open(f'{target}/bsl-analyzer.{name}', 'wb').write(get(f'https://raw.githubusercontent.com/{repo}/{version}/{name}'))
PY
fi

# Всё скачано — заменить прежний набор.
find docker-wheels -maxdepth 1 -type f \
  \( -name '*.whl' -o -name '*.tar.gz' -o -name '*.zip' -o -name 'bsl-analyzer*' \) -delete
mv "$tmp"/wheels/* docker-wheels/
echo "docker-wheels: $(ls docker-wheels | grep -vc '^fetch.sh$') файлов"
