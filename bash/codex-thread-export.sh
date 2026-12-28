#!/usr/bin/env bash
# Codex Exporter bash/zsh helper functions (v0.6+).
# Source from ~/.bashrc, ~/.zshrc, or another shell profile.

_codex_export_resolve_script() {
    if [ -n "${CODEX_THREAD_EXPORTER:-}" ] && [ -f "$CODEX_THREAD_EXPORTER" ]; then
        printf '%s\n' "$CODEX_THREAD_EXPORTER"
        return 0
    fi
    local candidate
    for candidate in \
        "${CODEX_EXPORT_FALLBACK_SCRIPT:-}" \
        "$HOME/.codex-tools/Export-CodexThread.py" \
        "$HOME/.agents/skills/codex-thread-export/scripts/Export-CodexThread.py"
    do
        if [ -f "$candidate" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

_codex_export_python() {
    if [ -n "${CODEX_EXPORT_PYTHON:-}" ]; then
        if [ ! -x "$CODEX_EXPORT_PYTHON" ]; then return 1; fi
        printf '%s\n' "$CODEX_EXPORT_PYTHON"
    elif command -v python3 >/dev/null 2>&1; then
        command -v python3
    elif command -v python >/dev/null 2>&1; then
        command -v python
    else
        return 1
    fi
}

_codex_export_run() {
    local script python route
    python=$(_codex_export_python) || {
        printf '%s\n' 'codex-export: Python not found; set CODEX_EXPORT_PYTHON to its executable' >&2
        return 2
    }
    if [ -n "${CODEX_THREAD_EXPORTER:-}" ]; then
        if [ ! -f "$CODEX_THREAD_EXPORTER" ]; then
            printf 'codex-export: configured exporter not found: %s\n' "$CODEX_THREAD_EXPORTER" >&2
            return 2
        fi
        "$python" "$CODEX_THREAD_EXPORTER" "$@"
        return
    fi
    script=$(_codex_export_resolve_script) || script=''
    # Prefer pip upgrades, while a newer standalone copy remains usable without pip.
    route=$("$python" -c '
import importlib.util, pathlib, re, sys
spec = importlib.util.find_spec("codex_exporter")
def version(path):
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8")[:65536]
        match = re.search(r"(?m)^__version__\s*=\s*[^0-9]*([0-9]+(?:\.[0-9]+)*)", text)
        return tuple(map(int, match.group(1).split("."))) if match else ()
    except (OSError, UnicodeError):
        return ()
module = version(pathlib.Path(spec.origin).with_name("cli.py")) if spec and spec.origin else ()
print("module" if spec and module >= version(sys.argv[1]) else "script" if sys.argv[1] else "console")
' "$script") || return
    if [ "$route" = 'module' ]; then
        "$python" -m codex_exporter "$@"
    elif [ "$route" = 'script' ]; then
        "$python" "$script" "$@"
    elif command -v codex-export >/dev/null 2>&1; then
        command codex-export "$@"
    else
        printf '%s\n' 'codex-export: package or standalone exporter not found; install codex-exporter or set CODEX_THREAD_EXPORTER' >&2
        return 2
    fi
}

_codex_export_require() {
    if [ "$3" -lt "$2" ]; then
        printf 'Usage: %s\n' "$1" >&2
        return 2
    fi
}

# Use the same project filters and grouping for local and connected sessions.
# cdx-sessions --project 'A' --project 'B' --group-by project --sort 'modified:desc' --pager=never
# cdx-sessions --source all --cloud-endpoint stdio --role parent --group-by project --group-sort count:desc
# cdx-sessions --source cloud --cloud-export 'account export.zip' --json
# cdx-turns UUID --sort turn:desc --page-size 20
codex-exporter() { _codex_export_run "$@"; }
cdx-help() { _codex_export_run --help "$@"; }
cdx-sessions() { _codex_export_run --list-sessions "$@"; }
cdx-browse() { _codex_export_run --browse --mode thread "$@"; }
cdx-config() { _codex_export_run --show-config "$@"; }
cdx-tokenizer() { _codex_export_run --tokenizer-info "$@"; }
cdx-set-dir() {
    if [ "$#" -gt 0 ] && [ "${1#-}" = "$1" ]; then local directory=$1; shift; _codex_export_run --set-default-out-dir "$directory" "$@"
    else _codex_export_run --choose-default-out-dir "$@"
    fi
}
cdx-set-template() {
    if [ "$#" -gt 0 ] && [ "${1#-}" = "$1" ]; then local template=$1; shift; _codex_export_run --set-filename-template "$template" "$@"
    else _codex_export_run --print-filename-template "$@"
    fi
}
cdx-latest() {
    local mode=thread
    if [ "$#" -gt 0 ] && [ "${1#-}" = "$1" ]; then mode=$1; shift; fi
    _codex_export_run --latest-session --mode "$mode" "$@"
}
cdx-list() { _codex_export_require "cdx-list SESSION [options]" 1 "$#" || return; local sid=$1; shift; _codex_export_run --session-id "$sid" --list "$@"; }
cdx-responses() { _codex_export_require "cdx-responses SESSION [options]" 1 "$#" || return; local sid=$1; shift; _codex_export_run --session-id "$sid" --list-responses "$@"; }

# The CLI resolves cloud links, including those passed to existing --session-id
# helpers. Only cdx-cloud-web forces interactive capture of a bare ID.
cdx-cloud() {
    local sources=()
    while [ "$#" -gt 0 ] && [ "${1#-}" = "$1" ]; do
        if [ -z "$1" ]; then printf '%s\n' 'Expected a non-empty cloud thread ID or link.' >&2; return 2; fi
        sources+=(--cloud-thread "$1")
        shift
    done
    _codex_export_require "cdx-cloud SESSION... [-- options]" 1 "${#sources[@]}" || return
    if [ "${1:-}" = '--' ]; then shift; fi
    _codex_export_run "${sources[@]}" --mode thread --tool-outputs full "$@"
}
cdx-cloud-web() {
    case "${1:-}" in
        ''|-*) printf '%s\n' 'Usage: cdx-cloud-web SESSION [options]' >&2; return 2 ;;
    esac
    local sid=$1; shift
    if [ "${1:-}" = '--' ]; then shift; fi
    if [ "$#" -gt 0 ] && [ "${1#-}" = "$1" ]; then
        printf '%s\n' 'Use cdx-cloud SESSION... --cloud-web for multiple pages.' >&2
        return 2
    fi
    _codex_export_run --cloud-thread "$sid" --cloud-web --mode thread --tool-outputs full "$@"
}

cdx-thread() {
    _codex_export_require "cdx-thread SESSION [options]" 1 "$#" || return
    local sid=$1; shift
    _codex_export_run --session-id "$sid" --mode thread --tool-outputs full "$@"
}
cdx-thread-clip() {
    _codex_export_require "cdx-thread-clip SESSION [options]" 1 "$#" || return
    local sid=$1; shift
    _codex_export_run --session-id "$sid" --mode thread --tool-outputs full --clipboard "$@"
}
cdx-response() {
    _codex_export_require "cdx-response SESSION [options]" 1 "$#" || return
    local sid=$1; shift
    _codex_export_run --session-id "$sid" --mode last-response --wrap-md --clipboard --tool-outputs full "$@"
}
cdx-response-block() {
    _codex_export_require "cdx-response-block SESSION RESPONSE [options]" 2 "$#" || return
    local sid=$1 n=$2; shift 2
    _codex_export_run --session-id "$sid" --mode response --response "$n" --wrap-md --clipboard --tool-outputs full "$@"
}
cdx-turn() {
    _codex_export_require "cdx-turn SESSION RESPONSE [options]" 2 "$#" || return
    local sid=$1 n=$2; shift 2
    _codex_export_run --session-id "$sid" --mode turn --response "$n" --no-ui-style --tool-outputs full "$@"
}
cdx-last() {
    _codex_export_require "cdx-last SESSION TURNS [options]" 2 "$#" || return
    local sid=$1 n=$2; shift 2
    _codex_export_run --session-id "$sid" --mode thread --last-n-turns "$n" "$@"
}
cdx-live() {
    _codex_export_require "cdx-live SESSION [options]" 1 "$#" || return
    local sid=$1; shift
    _codex_export_run --session-id "$sid" --mode thread --live-context "$@"
}
cdx-batch() {
    _codex_export_require "cdx-batch SESSION... [-- options]" 1 "$#" || return
    local args=() id
    while [ "$#" -gt 0 ] && [ "${1#-}" = "$1" ]; do
        id=$1; shift
        args+=(--session-id "$id")
    done
    if [ "${1:-}" = '--' ]; then shift; fi
    _codex_export_run "${args[@]}" --mode thread --include-session-short-id "$@"
}
cdx-final() {
    _codex_export_require "cdx-final SESSION [options]" 1 "$#" || return
    local sid=$1; shift
    _codex_export_run --session-id "$sid" --mode last-substantial --wrap-md --clipboard --tool-outputs full "$@"
}
cdx-msg() {
    _codex_export_require "cdx-msg SESSION MESSAGE [options]" 2 "$#" || return
    local sid=$1 n=$2; shift 2
    _codex_export_run --session-id "$sid" --mode message --message "$n" --plain --clipboard "$@"
}
cdx-range() {
    _codex_export_require "cdx-range SESSION FIRST LAST [options]" 3 "$#" || return
    local sid=$1 first=$2 last=$3; shift 3
    _codex_export_run --session-id "$sid" --mode range --from-message "$first" --to-message "$last" --plain --clipboard "$@"
}
cdx-open() {
    local directory
    directory=$(_codex_export_run --print-out-dir "$@") || return
    directory=${directory##*$'\n'}
    if [ -z "$directory" ]; then printf '%s\n' 'Exporter returned no output directory.' >&2; return 2; fi
    mkdir -p "$directory"
    if command -v open >/dev/null 2>&1; then open "$directory"
    elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$directory"
    else printf '%s\n' "$directory"
    fi
}

cdx-since() {
    _codex_export_require "cdx-since SESSION SELECTOR [--since-occurrence N] [options]" 2 "$#" || return
    local sid=$1 selector=$2; shift 2
    _codex_export_run --session-id "$sid" --mode thread --since "$selector" "$@"
}
cdx-since-text() {
    _codex_export_require "cdx-since-text SESSION TEXT [--since-occurrence N] [options]" 2 "$#" || return
    local sid=$1 selector=$2; shift 2
    # Canonical order is SESSION TEXT; recognize the historical TEXT UUID spelling only unambiguously.
    local uuid='^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$' swap
    local share='^[cC][xX]_[0-9a-fA-F]{32}$'
    if [[ ! $sid =~ $uuid && ! $sid =~ $share && $selector =~ $uuid ]]; then
        # A URL inside a historical prompt is still literal text. Protect only
        # supported link prefixes, keeping the original case for the CLI.
        local prefix
        prefix=$(printf '%.32s' "$sid" | LC_ALL=C tr '[:upper:]' '[:lower:]')
        case "$prefix" in
            codex://threads/*|https://chatgpt.com/local/*|https://chatgpt.com/s/*) ;;
            *) swap=$sid; sid=$selector; selector=$swap ;;
        esac
    fi
    _codex_export_run --session-id "$sid" --mode thread --since-text "$selector" "$@"
}
cdx-since-turn() {
    _codex_export_require "cdx-since-turn SESSION TURN [--since-occurrence N] [options]" 2 "$#" || return
    local sid=$1 selector=$2; shift 2
    _codex_export_run --session-id "$sid" --mode thread --since-turn "$selector" "$@"
}
cdx-since-id() {
    _codex_export_require "cdx-since-id SESSION ID [--since-occurrence N] [options]" 2 "$#" || return
    local sid=$1 selector=$2; shift 2
    _codex_export_run --session-id "$sid" --mode thread --since-id "$selector" "$@"
}
cdx-since-time() {
    _codex_export_require "cdx-since-time SESSION TIME [--since-occurrence N] [options]" 2 "$#" || return
    local sid=$1 selector=$2; shift 2
    _codex_export_run --session-id "$sid" --mode thread --since-time "$selector" "$@"
}
cdx-turns() {
    _codex_export_require "cdx-turns SESSION [options]" 1 "$#" || return
    local sid=$1; shift
    _codex_export_run --session-id "$sid" --list-turns "$@"
}
cdx-project() {
    _codex_export_require "cdx-project PROJECT [options]" 1 "$#" || return
    local project=$1; shift
    _codex_export_run --project "$project" --mode thread "$@"
}
cdx-fast() {
    _codex_export_require "cdx-fast SESSION [options]" 1 "$#" || return
    local sid=$1; shift
    _codex_export_run --session-id "$sid" --mode thread --fast "$@"
}
cdx-audit() { _codex_export_run --audit-sessions "$@"; }
cdx-chatgpt() {
    _codex_export_require "cdx-chatgpt ARCHIVE [options]" 1 "$#" || return
    local archive=$1; shift
    _codex_export_run --chatgpt-export "$archive" "$@"
}
cdx-archive-config() { _codex_export_run --show-archive-config "$@"; }
