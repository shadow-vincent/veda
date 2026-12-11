#!/bin/sh
set -eu

veda_folder=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
veda_launcher="$veda_folder/veda.py"
veda_python_probe='import sqlite3, sys; raise SystemExit(sys.version_info < (3, 10))'

for veda_python in "$veda_folder/.venv/bin/python" python3 python; do
    if command -v "$veda_python" >/dev/null 2>&1 && "$veda_python" -I -c "$veda_python_probe" >/dev/null 2>&1; then
        exec "$veda_python" "$veda_launcher" launch "$@"
    fi
done

for veda_uv in uv "${HOME:-}/.local/bin/uv" "${HOME:-}/.cargo/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
    if command -v "$veda_uv" >/dev/null 2>&1; then
        exec "$veda_uv" --no-config run --no-project --no-progress --python '>=3.10' python "$veda_launcher" launch "$@"
    fi
done

printf '%s\n' 'Veda 需要 Python 3.10 或更新版本，也可以安装 uv 后重新打开。' >&2
exit 1
