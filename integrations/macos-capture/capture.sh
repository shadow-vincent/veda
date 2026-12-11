#!/bin/sh
# Run on selected text passed as stdin by macOS Shortcuts.
set -eu
umask 077

capture_program_dir=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
capture_python=${VEDA_PYTHON:-python3}
capture_port=${VEDA_CAPTURE_PORT:-8765}
capture_sensitivity=${VEDA_CAPTURE_SENSITIVITY:-internal}
capture_source_ref=${VEDA_CAPTURE_SOURCE_REF:-macOS Shortcuts selection}

if [ -z "${VEDA_CAPTURE_TOKEN:-}" ]; then
    capture_keychain_service=${VEDA_CAPTURE_KEYCHAIN_SERVICE:-veda-macos-capture}
    VEDA_CAPTURE_TOKEN=$(security find-generic-password -s "$capture_keychain_service" -w)
    export VEDA_CAPTURE_TOKEN
fi
if [ -z "$VEDA_CAPTURE_TOKEN" ]; then
    printf '%s\n' 'Veda Capture 令牌为空。' >&2
    exit 1
fi

capture_input=$(mktemp "${TMPDIR:-/tmp}/veda-capture.XXXXXXXX")
trap 'rm -f "$capture_input"' EXIT
trap 'exit 1' HUP INT TERM
cat > "$capture_input"
if [ ! -s "$capture_input" ]; then
    printf '%s\n' '请选择要采集的文字。' >&2
    exit 1
fi
capture_digest=$(shasum -a 256 "$capture_input")
capture_digest=${capture_digest%% *}
set -- gateway capture --port "$capture_port" --source chatgpt_capture \
    --token-env VEDA_CAPTURE_TOKEN --request-id "$capture_digest" \
    --sensitivity "$capture_sensitivity" --source-ref "$capture_source_ref"
if [ -n "${VEDA_CAPTURE_PROJECT_ID:-}" ]; then
    set -- "$@" --project-id "$VEDA_CAPTURE_PROJECT_ID"
fi
"$capture_python" "$capture_program_dir/veda.py" "$@" < "$capture_input"
