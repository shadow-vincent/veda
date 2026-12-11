#!/bin/sh
set -eu
veda_folder=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
PATH="/opt/homebrew/bin:/usr/local/bin:${PATH:-/usr/bin:/bin}"
export PATH
exec /bin/sh "$veda_folder/打开 Veda.sh" "$@"
