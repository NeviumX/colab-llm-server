#!/usr/bin/env bash
# 各スクリプト共通の設定読み込みと関数。source して使う。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="$ROOT/.state"
CONFIG_DIR="$ROOT/config"
TUNNEL_PID_FILE="$STATE_DIR/tunnel.pid"
DRIVE_CHOICE_FILE="$STATE_DIR/drive-choice"
DRIVE_TOKEN_LOCAL="$STATE_DIR/drive-token.json"
LEDGER_LOCAL="$STATE_DIR/model-sources.json"
mkdir -p "$STATE_DIR"

# Windows のエディターで CRLF 保存された設定ファイルでも読めるよう \r を取り除いてから読む
load_config() {
    # shellcheck disable=SC1090
    source <(tr -d '\r' < "$1")
}
load_config "$CONFIG_DIR/config.env"
[[ -f "$CONFIG_DIR/config.local.env" ]] && load_config "$CONFIG_DIR/config.local.env"
# shellcheck source=messages.sh
source "$ROOT/lib/messages.sh"

# ssh が標準入力を横取りしないよう、手元の入力は記述子 3 に退避して標準入力は空にする
exec 3<&0 </dev/null

HF_TOKEN="${HF_TOKEN:-}"
API_KEY="${API_KEY:-}"
RETRY_UNTIL_ASSIGNED="${RETRY_UNTIL_ASSIGNED:-0}"
RETRY_INTERVAL_SEC="${RETRY_INTERVAL_SEC:-30}"
LLM_EXTRA_RUNNER_ENV="${LLM_EXTRA_RUNNER_ENV:-}"

export COLAB_SESSION
command -v colab >/dev/null 2>&1 || export PATH="$HOME/.local/bin:$PATH"

SSH_HOST="${SSH_HOST:-colab-llm-server}"
SSH_OPTS=(-F "$CONFIG_DIR/ssh_config")
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"

# Colab VM 側のパス
STAGE_DIR="${STAGE_DIR:-$VM_ROOT/.llm-colab-cli}"
VM_MODELS="${VM_MODELS:-$VM_ROOT/models}"
REMOTE_LOG="${REMOTE_LOG:-$VM_ROOT/llm-server.log}"
TMUX_SESSION=llm-server
DRIVE_MOUNT="${DRIVE_MOUNT:-$VM_ROOT/drive}"
DRIVE_ROOT="$DRIVE_MOUNT/MyDrive/$DRIVE_FOLDER"
# shellcheck disable=SC2034  # remote_env で Colab VM に渡す
DRIVE_MODELS="$DRIVE_ROOT/models"
# shellcheck disable=SC2034  # remote_env で Colab VM に渡す
DRIVE_CACHE_BIN="$DRIVE_ROOT/cache/bin"
# shellcheck disable=SC2034  # remote_env で Colab VM に渡す
DRIVE_LEDGER="$DRIVE_ROOT/model-sources.json"
KEEPALIVE_SEC=604800

EXIT_MARK='[colab-llm-server] server exited'
PORT_ERR_RE='already in use|address in use|eaddrinuse'

log()  { printf '\033[36m[%s]\033[0m %s\n' "$(date +%H:%M:%S)" "$*"; }
warn() { printf '\033[33m[%s] %s\033[0m\n' "$(date +%H:%M:%S)" "$*" >&2; }
die()  { printf '\033[31m[%s] %s\033[0m\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

strip_controls() {
    if command -v python3 >/dev/null 2>&1; then
        python3 "$ROOT/lib/strip_controls.py"
    else
        cat
    fi
}

require_cmds() {
    local c
    for c in "$@"; do
        command -v "$c" >/dev/null 2>&1 || die "$(msg cmd_missing "$c")"
    done
}

quoted() { printf '%q' "$1"; }

ask() { read -r -u 3 -p "$1" REPLY; }

check_choice() {
    local name="$1" value="$2" c
    shift 2
    [[ -z "$value" ]] && return 0
    for c in "$@"; do [[ "$value" == "$c" ]] && return 0; done
    die "$(msg bad_choice "$name" "$value" "$*")"
}

validate_local_config() {
    check_choice SERVER_MODE "$SERVER_MODE" router single
    check_choice USE_DRIVE "$USE_DRIVE" ask 1 api 0
    check_choice MODEL_SOURCE "$MODEL_SOURCE" drive url
    check_choice FLASH_ATTN "$FLASH_ATTN" on off auto
    check_choice PRELOAD_MODEL "$PRELOAD_MODEL" ask none
    check_choice RETRY_UNTIL_ASSIGNED "$RETRY_UNTIL_ASSIGNED" 0 1
    check_choice ON_GPU_MISMATCH "$ON_GPU_MISMATCH" ask stop retry continue
    [[ "$RETRY_INTERVAL_SEC" =~ ^[1-9][0-9]*$ ]] || die "$(msg bad_positive_int RETRY_INTERVAL_SEC "$RETRY_INTERVAL_SEC")"
}

# ---- Colab CLI & 共有 SSH 接続 ----
session_exists() {
    local out
    out="$(colab status -s "$COLAB_SESSION" 2>&1)" || return 1
    ! grep -qi "not found" <<<"$out"
}

ctl() { ssh "${SSH_OPTS[@]}" -O "$1" "${@:2}" "$SSH_HOST"; }

stop_master() { ctl exit >/dev/null 2>&1 || true; }

ensure_master() {
    ctl check >/dev/null 2>&1 && return 0
    (
        flock 9
        ctl check >/dev/null 2>&1 && exit 0
        setsid -w ssh "${SSH_OPTS[@]}" -o ControlMaster=yes -N -f "$SSH_HOST"
    ) 9>"$HOME/.ssh/colab-cm-$COLAB_SESSION.lock"
}

rssh() {
    if ! session_exists; then
        warn "$(msg no_runtime_skip_ssh "$COLAB_SESSION")"
        return 255
    fi
    ensure_master || return 255
    ssh "${SSH_OPTS[@]}" "$SSH_HOST" "$@"
}

remote_env() {
    local v out=""
    for v in "$@"; do out+="$v=$(printf '%q' "${!v}") "; done
    printf '%s' "$out"
}

wait_ssh() {
    local i err
    for i in 1 2 3 4 5 6; do
        err="$(rssh true 2>&1 >/dev/null)" && return 0
        if grep -q "429" <<<"$err"; then
            warn "$(msg ssh_busy_429 "$i")"
        else
            warn "$(msg ssh_waiting "$i")"
        fi
        sleep 10
    done
    die "$(msg ssh_failed)"
}

check_gpu() {
    local gpu want="$EXPECT_GPU_REGEX"
    gpu="$(rssh "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader" 2>/dev/null | head -n 1 || true)"
    log "$(msg gpu_line "${gpu:-$(msg gpu_unknown)}")"
    if [[ -z "$want" ]]; then
        [[ "$GPU" == G4 ]] && return 0
        want="$GPU"
    fi
    [[ "$gpu" =~ $want ]] && return 0

    warn "$(msg gpu_mismatch "$want")"
    case "$ON_GPU_MISMATCH" in
        continue) return 0 ;;
        retry)
            warn "$(msg gpu_mismatch_retrying "$RETRY_INTERVAL_SEC")"
            stop_master
            colab stop -s "$COLAB_SESSION" || true
            return 2
            ;;
        stop) REPLY=n ;;
        *) ask "$(msg gpu_continue_prompt)" || REPLY=n ;;
    esac
    [[ "$REPLY" =~ ^[yY] ]] && return 0

    log "$(msg stopping_to_save)"
    stop_master
    colab stop -s "$COLAB_SESSION" || true
    die "$(msg gpu_aborted)"
}

# ランタイムを作成（または既存を再利用）し、SSH 接続と GPU 確認まで完了させる。
# RETRY_UNTIL_ASSIGNED=1 のときは GPU を確保できるまで RETRY_INTERVAL_SEC 間隔で繰り返す。
ensure_runtime() {
    local new_args=(-s "$COLAB_SESSION" --gpu "$GPU")
    [[ "$HIGH_MEM" == 1 ]] && new_args+=(--high-mem)

    local attempt=0 out rc gpu_rc
    while true; do
        if session_exists; then
            log "$(msg runtime_exists "$COLAB_SESSION")"
        else
            attempt=$((attempt + 1))
            stop_master
            if (( attempt == 1 )); then
                log "$(msg runtime_creating "colab new ${new_args[*]}")"
            fi
            rc=0
            out="$(colab new "${new_args[@]}" 2>&1)" || rc=$?
            # Ctrl+C 等のシグナル終了は即座に抜ける
            if (( rc >= 128 )); then
                exit "$rc"
            fi
            if (( rc != 0 )); then
                if [[ -n "${out//[[:space:]]/}" ]]; then
                    printf '%s\n' "$out" | tail -n 5 | sed 's/^/    /' >&2
                fi
                if [[ "$RETRY_UNTIL_ASSIGNED" != 1 ]]; then
                    die "$(msg runtime_create_failed "$GPU")"
                fi
                warn "$(msg runtime_retry_wait "$GPU" "$attempt" "$RETRY_INTERVAL_SEC")"
                sleep "$RETRY_INTERVAL_SEC"
                continue
            fi
            printf '%s\n' "$out"
            if (( attempt > 1 )); then
                log "$(msg runtime_assigned_after_retry "$attempt")"
            fi
        fi

        log "$(msg ssh_connecting)"
        wait_ssh
        gpu_rc=0
        check_gpu || gpu_rc=$?
        if (( gpu_rc == 2 )); then
            sleep "$RETRY_INTERVAL_SEC"
            continue
        fi
        return "$gpu_rc"
    done
}

# ---- Google ドライブ & Drive API ----
DRIVE_READY=0

drive_mounted() { rssh "test -d $(quoted "$DRIVE_MOUNT/MyDrive")" 2>/dev/null; }

detect_drive() {
    DRIVE_READY=0
    if [[ "$USE_DRIVE" != 0 && "$USE_DRIVE" != api ]] && drive_mounted; then
        DRIVE_READY=1
    fi
    return 0
}

ARGS=()
parse_drive_flags() {
    ARGS=()
    local a
    for a in "$@"; do
        case "$a" in
            --drive) USE_DRIVE=1 ;;
            --no-drive) USE_DRIVE=0 ;;
            --drive-api) USE_DRIVE=api ;;
            --retry) RETRY_UNTIL_ASSIGNED=1 ;;
            --no-retry) RETRY_UNTIL_ASSIGNED=0 ;;
            *) ARGS+=("$a") ;;
        esac
    done
}

decide_drive() {
    if [[ "$USE_DRIVE" != ask ]]; then
        printf '%s' "$USE_DRIVE" > "$DRIVE_CHOICE_FILE"
        return 0
    fi
    if [[ -f "$DRIVE_CHOICE_FILE" ]] && session_exists; then
        USE_DRIVE="$(cat "$DRIVE_CHOICE_FILE")"
        return 0
    fi
    ask "$(msg drive_ask)" || REPLY=y
    if [[ "$REPLY" =~ ^[nN] ]]; then USE_DRIVE=0; else USE_DRIVE=1; fi
    printf '%s' "$USE_DRIVE" > "$DRIVE_CHOICE_FILE"
}

ensure_drive() {
    DRIVE_READY=0
    [[ "$USE_DRIVE" == 1 ]] || return 0
    if drive_mounted; then
        log "$(msg drive_already)"
        DRIVE_READY=1
        return 0
    fi
    log "$(msg drive_mounting)"
    PATH="$ROOT/lib/browser:$PATH" BROWSER=open-url.sh colab drivemount -s "$COLAB_SESSION" "$DRIVE_MOUNT" <&3 || true
    if drive_mounted; then
        DRIVE_READY=1
        log "$(msg drive_ready "MyDrive/$DRIVE_FOLDER")"
    else
        warn "$(msg drive_failed)"
    fi
}

flush_drive() {
    drive_mounted || return 0
    log "$(msg drive_flushing)"
    local out
    if out="$(printf 'from google.colab import drive\ndrive.flush_and_unmount()\nprint("FLUSHED")\n' |
              colab exec -s "$COLAB_SESSION" --timeout 300 2>&1)" && grep -q FLUSHED <<<"$out"; then
        log "$(msg drive_flushed)"
    else
        printf '%s\n' "$out" | tail -n 5 | sed 's/^/    /' >&2
        warn "$(msg drive_flush_failed)"
    fi
}

drive_client_file() {
    local p
    case "$DRIVE_OAUTH_CLIENT" in
        /*) p="$DRIVE_OAUTH_CLIENT" ;;
        *)  p="$ROOT/$DRIVE_OAUTH_CLIENT" ;;
    esac
    if [[ ! -f "$p" && -f "$ROOT/drive-oauth-client.json" ]]; then
        p="$ROOT/drive-oauth-client.json"
    fi
    printf '%s' "$p"
}

drive_oauth() {
    MSG_LANG="$MSG_LANG" python3 "$ROOT/lib/drive_oauth.py" "$1" \
        --client "$(drive_client_file)" --token "$DRIVE_TOKEN_LOCAL" "${@:2}"
}

drive_api_wanted() {
    [[ "$USE_DRIVE_API" == 1 && ( "$DRIVE_READY" == 1 || "$USE_DRIVE" == api ) ]]
}

ensure_drive_api_local() {
    [[ "$USE_DRIVE" == api ]] || return 0
    USE_DRIVE_API=1
    local cf
    cf="$(drive_client_file)"
    [[ -f "$cf" ]] || die "$(msg drive_api_need_client_mode "$DRIVE_OAUTH_CLIENT")"
    if [[ ! -f "$DRIVE_TOKEN_LOCAL" ]]; then
        log "$(msg drive_api_authorize)"
        drive_oauth authorize <&3 || die "$(msg drive_api_auth_failed)"
    fi
}

ensure_drive_api() {
    drive_api_wanted || return 0
    local cf
    cf="$(drive_client_file)"
    if [[ ! -f "$cf" ]]; then
        [[ "$USE_DRIVE" == api ]] && die "$(msg drive_api_need_client_mode "$DRIVE_OAUTH_CLIENT")"
        log "$(msg drive_api_no_client "$DRIVE_OAUTH_CLIENT")"
        return 0
    fi
    if [[ ! -f "$DRIVE_TOKEN_LOCAL" ]]; then
        log "$(msg drive_api_authorize)"
        drive_oauth authorize <&3 || {
            [[ "$USE_DRIVE" == api ]] && die "$(msg drive_api_auth_failed)"
            warn "$(msg drive_api_auth_failed)"
            return 0
        }
    fi
    send_drive_token ask || true
}

send_drive_token() {
    local mode="${1:-}" out="" code=0 cf
    drive_api_wanted || return 0
    cf="$(drive_client_file)"
    [[ -f "$cf" && -f "$DRIVE_TOKEN_LOCAL" ]] || return 0
    out="$(drive_oauth access)" || code=$?
    if [[ "$code" == 3 && "$mode" == ask ]]; then
        warn "$(msg drive_api_reauthorize)"
        code=0
        if drive_oauth authorize <&3; then out="$(drive_oauth access)" || code=$?; else code=1; fi
    fi
    if [[ "$code" != 0 ]]; then
        warn "$(msg drive_api_token_failed)"
        return 1
    fi
    printf '%s' "$out" | rssh "umask 077 && mkdir -p $(quoted "$STAGE_DIR/state") && chmod 700 $(quoted "$STAGE_DIR/state") &&
        cat > $(quoted "$STAGE_DIR/state/.drive-token.tmp") &&
        mv -f $(quoted "$STAGE_DIR/state/.drive-token.tmp") $(quoted "$STAGE_DIR/state/drive-token.json")" ||
        { warn "$(msg drive_api_send_failed)"; return 1; }
}

clear_drive_token() {
    rssh "rm -f $(quoted "$STAGE_DIR/state/drive-token.json")" >/dev/null 2>&1 || true
}

# ---- ファイル転送・台帳同期 ----
tokens_json() {
    local name value out="" sep=""
    for name in HF_TOKEN; do
        value="${!name:-}"
        [[ -n "$value" ]] || continue
        if [[ ! "$value" =~ ^[A-Za-z0-9_.:-]+$ ]]; then
            warn "$(msg token_invalid "$name")"
            continue
        fi
        out+="$sep\"$name\":\"$value\""
        sep=","
    done
    printf '{%s}' "$out"
}

upload_tokens() {
    tokens_json | rssh "umask 077 && mkdir -p $(quoted "$STAGE_DIR/state") && chmod 700 $(quoted "$STAGE_DIR/state") &&
                        cat > $(quoted "$STAGE_DIR/state/tokens.json")" ||
        warn "$(msg token_upload_failed)"
}

upload_ledger() {
    [[ -f "$LEDGER_LOCAL" ]] || return 0
    rssh "umask 077 && mkdir -p $(quoted "$STAGE_DIR/state") && chmod 700 $(quoted "$STAGE_DIR/state") &&
          cat > $(quoted "$STAGE_DIR/state/model-sources.local.json")" < "$LEDGER_LOCAL" ||
        warn "$(msg ledger_upload_failed)"
}

pull_ledger() {
    local tmp
    tmp="$(mktemp)"
    if rssh "p=\$(cat $(quoted "$STAGE_DIR/state/ledger-path") 2>/dev/null) && test -f \"\$p\" && cat \"\$p\"" > "$tmp" 2>/dev/null &&
       [[ -s "$tmp" ]]; then
        python3 "$ROOT/lib/model_sources.py" merge --into "$LEDGER_LOCAL" --from "$tmp" || warn "$(msg ledger_pull_failed)"
    fi
    rm -f "$tmp"
}

upload_files() {
    local stage cfg_items=() f
    stage="$(quoted "$STAGE_DIR")"
    for f in models.txt models.local.txt presets.ini presets.local.ini; do
        [[ -f "$CONFIG_DIR/$f" ]] && cfg_items+=("config/$f")
    done
    tar -C "$ROOT" --exclude=__pycache__ --transform 's#^lib/##' \
        -cf - lib/model_sources.py lib/model_fetch.py lib/router_gateway.py "${cfg_items[@]}" |
        rssh "mkdir -p $stage/state $stage/config && chmod 755 $stage && chmod 700 $stage/state &&
              rm -f $stage/config/* &&
              tar -C $stage --no-same-owner --no-same-permissions -xf -" ||
        die "$(msg upload_failed)"
    upload_tokens
    upload_ledger
}

# ---- モデル一覧と対話選択 ----
NEW_INTERACTIVE_URL=""

list_remote_models_json() {
    local drive_arg=""
    [[ "$DRIVE_READY" == 1 ]] && drive_arg="$DRIVE_MODELS"
    rssh "${LLM_EXTRA_RUNNER_ENV:-} MSG_LANG=$MSG_LANG python3 $(quoted "$STAGE_DIR/model_fetch.py") list \
        --models $(quoted "$VM_MODELS") --drive-models $(quoted "$drive_arg") \
        --drive-folder $(quoted "$DRIVE_FOLDER") --state $(quoted "$STAGE_DIR/state") \
        --use-drive-api $(quoted "$USE_DRIVE_API") --model-source $(quoted "$MODEL_SOURCE") \
        --catalog $(quoted "$STAGE_DIR/config/models.txt") --catalog $(quoted "$STAGE_DIR/config/models.local.txt") \
        --preset $(quoted "$STAGE_DIR/config/presets.ini") --preset $(quoted "$STAGE_DIR/config/presets.local.ini")" \
        2>/dev/null || printf '[]'
}

select_model_if_needed() {
    NEW_INTERACTIVE_URL=""
    [[ -n "$MODEL" || -n "$MODEL_REPO" ]] && return 0
    if [[ "$SERVER_MODE" == router && "$PRELOAD_MODEL" == none ]]; then
        return 0
    fi

    local json_list parsed count=0
    json_list="$(list_remote_models_json)"
    parsed="$(python3 - "$json_list" <<'PYEOF'
import json, sys
try:
    items = json.loads(sys.argv[1])
except Exception:
    items = []
for idx, m in enumerate(items, 1):
    locs = []
    if m.get("on_vm"): locs.append("VM")
    if m.get("on_drive"): locs.append("Drive")
    if m.get("in_catalog") and not locs: locs.append("Catalog")
    sz = int(m.get("size") or 0)
    if sz >= 1024 ** 3:
        sz_txt = f"{sz / (1024 ** 3):.1f} GB"
    elif sz >= 1024 ** 2:
        sz_txt = f"{sz / (1024 ** 2):.1f} MB"
    elif sz > 0:
        sz_txt = f"{sz} B"
    else:
        sz_txt = ""
    tag = ", ".join(locs + ([sz_txt] if sz_txt else []))
    print(f"ITEM\t{m['id']}\t  {idx}) {m['id']}" + (f"  [{tag}]" if tag else ""))
PYEOF
)"
    local ids=() lines=() kind mid text
    while IFS=$'\t' read -r kind mid text; do
        [[ "$kind" == ITEM ]] || continue
        ids+=("$mid")
        lines+=("$text")
    done <<<"$parsed"
    count="${#ids[@]}"

    if (( count > 0 )); then
        echo
        log "$(msg model_list_header)"
        printf '%s\n' "${lines[@]}"
        echo
        while true; do
            if [[ "$SERVER_MODE" == router ]]; then
                ask "$(msg model_pick_router)" || { MODEL=""; return 0; }
                REPLY="${REPLY#"${REPLY%%[![:space:]]*}"}"
                REPLY="${REPLY%"${REPLY##*[![:space:]]}"}"
                if [[ -z "$REPLY" || "$REPLY" == 0 ]]; then
                    MODEL=""
                    return 0
                fi
            else
                ask "$(msg model_pick_single "$count")" || die "$(msg r_single_need_model)"
                REPLY="${REPLY#"${REPLY%%[![:space:]]*}"}"
                REPLY="${REPLY%"${REPLY##*[![:space:]]}"}"
            fi

            if [[ "$REPLY" =~ ^[0-9]+$ ]] && (( REPLY >= 1 && REPLY <= count )); then
                MODEL="${ids[$((REPLY - 1))]}"
                return 0
            elif [[ "$REPLY" =~ ^[uU]$ ]]; then
                break
            elif [[ "$REPLY" == https://* || "$REPLY" == hf:* ]]; then
                MODEL="$REPLY"
                NEW_INTERACTIVE_URL="$REPLY"
                return 0
            fi
            warn "$(msg model_bad_selection)"
        done
    else
        if [[ "$SERVER_MODE" == router ]]; then
            ask "$(msg model_none_router)" || { MODEL=""; return 0; }
            REPLY="${REPLY//[[:space:]]/}"
            if [[ -z "$REPLY" ]]; then
                MODEL=""
                return 0
            fi
            MODEL="$REPLY"
            NEW_INTERACTIVE_URL="$REPLY"
            return 0
        fi
    fi

    while true; do
        ask "$(msg model_url_prompt)" || die "$(msg r_single_need_model)"
        REPLY="${REPLY//[[:space:]]/}"
        if [[ -n "$REPLY" ]]; then
            MODEL="$REPLY"
            NEW_INTERACTIVE_URL="$REPLY"
            return 0
        fi
    done
}

record_interactive_url_if_any() {
    [[ -n "$NEW_INTERACTIVE_URL" ]] || return 0
    python3 "$ROOT/lib/model_sources.py" append-catalog \
        --file "$CONFIG_DIR/models.local.txt" --source "$NEW_INTERACTIVE_URL" || true
    NEW_INTERACTIVE_URL=""
    upload_files
}

# ---- Colab VM 上のサーバー起動・監視 ----
remote_healthy() {
    rssh "curl -sf -m 5 http://127.0.0.1:$REMOTE_PORT/health >/dev/null" 2>/dev/null
}

remote_start() {
    # shellcheck disable=SC2034  # remote_env で Colab VM に渡す
    local FORCE_RESTART="${1:-0}"
    validate_local_config
    upload_files
    {
        printf 'API_KEY=%q\n' "$API_KEY"
        cat "$ROOT/lib/messages.sh" "$ROOT/lib/remote-setup.sh"
    } | rssh "$(remote_env STAGE_DIR VM_MODELS REMOTE_LOG TMUX_SESSION DRIVE_READY DRIVE_FOLDER DRIVE_MODELS \
                DRIVE_CACHE_BIN DRIVE_LEDGER USE_DRIVE_API MODEL_SOURCE MODEL_CACHE_DRIVE CACHE_BACKEND_DRIVE \
                AUTO_CLEAN_VM_MODELS SERVER_MODE MODELS_MAX MODEL MODEL_REPO MODEL_FILES MODEL_REVISION MMPROJ \
                MODEL_ALIAS LLAMA_CPP_REPO LLAMA_CPP_REF CONTEXT GPU_LAYERS PARALLEL FLASH_ATTN KV_CACHE_K \
                KV_CACHE_V JINJA REASONING_FORMAT SERVER_EXTRA_ARGS APT_PACKAGES REMOTE_PORT BACKEND_PORT \
                FORCE_RESTART MSG_LANG LLM_EXTRA_RUNNER_ENV) bash -s" 2>&1 | strip_controls
}

remote_poll() {
    local q_log
    q_log="$(quoted "$REMOTE_LOG")"
    rssh "if curl -sf -m 5 http://127.0.0.1:$REMOTE_PORT/health >/dev/null 2>&1; then echo HEALTHY;
          elif tail -n 40 $q_log 2>/dev/null | grep -qiE '$PORT_ERR_RE'; then echo PORT_IN_USE;
          elif tail -n 5 $q_log 2>/dev/null | grep -qF '$EXIT_MARK'; then echo EXITED;
          elif ! tmux has-session -t =$TMUX_SESSION 2>/dev/null; then echo NOT_RUNNING;
          else tail -c 400 $q_log 2>/dev/null | tr '\r' '\n' | grep -v '^[[:space:]]*\$' | tail -n 1; fi" \
        2>/dev/null || msg ssh_no_response
}

wait_healthy() {
    local deadline=$((SECONDS + HEALTH_TIMEOUT_MIN * 60)) status why retries=0
    while true; do
        status="$(remote_poll)"
        case "$status" in
            HEALTHY)
                rssh "touch $(quoted "$STAGE_DIR/state/server-active")" 2>/dev/null || true
                return 0
                ;;
            PORT_IN_USE|EXITED|NOT_RUNNING)
                case "$status" in
                    PORT_IN_USE) why="$(msg why_port_in_use "$REMOTE_PORT")" ;;
                    EXITED)      why="$(msg why_exited)" ;;
                    *)           why="$(msg why_not_running)" ;;
                esac
                (( retries < SETUP_RETRIES )) ||
                    die "$(msg retry_exhausted "$why" "$SETUP_RETRIES")"
                retries=$((retries + 1))
                warn "$(msg retry_setup "$why" "$retries" "$SETUP_RETRIES")"
                remote_start 1
                deadline=$((SECONDS + HEALTH_TIMEOUT_MIN * 60))
                ;;
            *)
                if [[ -n "${status//[[:space:]]/}" ]]; then
                    printf '    %s\n' "${status:0:160}" | strip_controls
                fi
                ;;
        esac
        (( SECONDS < deadline )) || die "$(msg start_timeout "$HEALTH_TIMEOUT_MIN")"
        sleep "$POLL_SEC"
    done
}

remote_stop_server() {
    rssh "$(remote_env STAGE_DIR VM_MODELS TMUX_SESSION) bash -s" >/dev/null 2>&1 <<'EOF' || true
rm -f "$STAGE_DIR/state/server-active"
tmux kill-session -t "=$TMUX_SESSION" 2>/dev/null || true
for _ in 1 2 3 4 5 6 7 8 9 10; do
    pids=""
    for d in /proc/[0-9]*; do
        p="${d#/proc/}"
        [ "$p" = "$$" ] || [ "$p" = "$PPID" ] && continue
        c="$(readlink "$d/cwd" 2>/dev/null || true)"
        e="$(readlink "$d/exe" 2>/dev/null || true)"
        cmd="$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null || true)"
        case "$c" in "$STAGE_DIR"|"$STAGE_DIR"/*|"$VM_MODELS"|"$VM_MODELS"/*) pids+="$p "; continue ;; esac
        case "$e" in "$STAGE_DIR"/*) pids+="$p "; continue ;; esac
        case "$cmd" in *"$STAGE_DIR/"*) pids+="$p "; continue ;; esac
    done
    [ -z "$pids" ] && break
    # shellcheck disable=SC2086
    kill $pids 2>/dev/null || true
    sleep 1
done
EOF
}

start_keepalive() {
    [[ "$KEEPALIVE" == 1 ]] || return 0
    local file="$STATE_DIR/keepalive.py"
    cat > "$file" <<EOF
import os, time
flag = $(python3 -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$STAGE_DIR/state/server-active")
end = time.time() + $KEEPALIVE_SEC
while time.time() < end:
    if not os.path.exists(flag):
        break
    time.sleep(2)
EOF
    setsid nohup colab exec -s "$COLAB_SESSION" -f "$file" --timeout "$KEEPALIVE_SEC" >/dev/null 2>&1 &
    disown 2>/dev/null || true
}

# ---- ローカルトンネル & 監視 ----
local_healthy() { curl -sf -m 5 "http://127.0.0.1:$LOCAL_PORT/health" >/dev/null 2>&1; }

local_port_in_use() { [[ -n "$(ss -ltnH "sport = :$LOCAL_PORT" 2>/dev/null)" ]]; }

FWD_SPEC="127.0.0.1:$LOCAL_PORT:127.0.0.1:$REMOTE_PORT"
KEEPALIVE_SSH_PID=""

open_link() {
    rssh true || return 1
    if [[ -z "$KEEPALIVE_SSH_PID" ]] || ! kill -0 "$KEEPALIVE_SSH_PID" 2>/dev/null; then
        # shellcheck disable=SC2016
        ssh "${SSH_OPTS[@]}" "$SSH_HOST" 'while kill -0 $PPID 2>/dev/null; do sleep 30; done' \
            </dev/null >/dev/null 2>&1 &
        KEEPALIVE_SSH_PID=$!
    fi
    ctl forward -L "$FWD_SPEC" >/dev/null 2>&1
}

close_link() {
    if [[ -n "$KEEPALIVE_SSH_PID" ]]; then
        kill "$KEEPALIVE_SSH_PID" 2>/dev/null || true
        KEEPALIVE_SSH_PID=""
    fi
    ctl cancel -L "$FWD_SPEC" >/dev/null 2>&1 || true
}

open_browser() {
    local url="http://localhost:$LOCAL_PORT"
    "$ROOT/lib/browser/open-url.sh" "$url" || true
}

print_endpoints() {
    local base="http://localhost:$LOCAL_PORT" key_disp
    if [[ -n "$API_KEY" ]]; then key_disp="(config.local.env API_KEY)"; else key_disp="$(msg ep_apikey_unset)"; fi
    echo
    echo "  $(msg ep_webui "$base")"
    echo "  $(msg ep_openai "$base/v1")"
    echo "  $(msg ep_anthropic "$base/v1/messages")"
    echo "  $(msg ep_mode "$SERVER_MODE")"
    echo "  $(msg ep_apikey "$key_disp")"
    echo
}

stop_tunnel() {
    local pid
    pid="$(cat "$TUNNEL_PID_FILE" 2>/dev/null)" || return 0
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null || true
        local i
        for i in 1 2 3 4 5; do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    fi
    rm -f "$TUNNEL_PID_FILE"
}

on_tunnel_exit() {
    close_link
    clear_drive_token
    rm -f "$TUNNEL_PID_FILE"
    echo
    warn "$(msg tunnel_closed)"
}

run_tunnel_foreground() {
    local other
    other="$(cat "$TUNNEL_PID_FILE" 2>/dev/null || true)"
    if [[ -n "$other" && "$other" != "$$" ]] && kill -0 "$other" 2>/dev/null && local_healthy; then
        log "$(msg tunnel_already)"
        [[ "$OPEN_BROWSER" == 1 ]] && open_browser
        print_endpoints
        return 0
    fi
    close_link
    if local_port_in_use; then
        die "$(msg local_port_busy "$LOCAL_PORT")"
    fi

    echo "$$" > "$TUNNEL_PID_FILE"
    trap on_tunnel_exit EXIT
    trap 'exit 130' INT TERM

    open_link || die "$(msg tunnel_failed)"
    local i
    for i in $(seq 1 30); do
        local_healthy && break
        sleep 1
    done
    local_healthy || die "$(msg tunnel_unreachable)"

    log "$(msg ready)"
    [[ "$OPEN_BROWSER" == 1 ]] && open_browser
    print_endpoints
    log "$(msg tunnel_hold)"
    watch_server
}

watch_server() {
    local fails=0 next_token=$((SECONDS + 2400)) next_ledger=$((SECONDS + 300))
    while true; do
        sleep "$WATCH_SEC"
        if (( SECONDS >= next_token )); then
            send_drive_token || true
            next_token=$((SECONDS + 2400))
        fi
        if (( SECONDS >= next_ledger )); then
            pull_ledger || true
            next_ledger=$((SECONDS + 300))
        fi
        if local_healthy; then
            fails=0
            continue
        fi
        fails=$((fails + 1))
        (( fails >= 2 )) || continue
        fails=0

        session_exists || { warn "$(msg runtime_stopped "$COLAB_SESSION")"; break; }
        if remote_healthy; then
            warn "$(msg tunnel_stuck)"
            open_link || warn "$(msg relink_retry_later)"
            continue
        fi
        warn "$(msg server_down_recovering)"
        send_drive_token || true
        remote_start 0
        wait_healthy
        open_link || warn "$(msg relink_retry_later)"
        log "$(msg recovered)"
    done
}

# ---- ランタイムのティアダウン ----
teardown_runtime() {
    if [[ -f "$TUNNEL_PID_FILE" ]]; then
        log "$(msg closing_tunnel)"
        stop_tunnel
    fi
    close_link
    if session_exists; then
        pull_ledger || true
        remote_stop_server
        flush_drive
        clear_drive_token
        stop_master
        log "$(msg stopping_runtime "$COLAB_SESSION")"
        colab stop -s "$COLAB_SESSION"
    else
        stop_master
        log "$(msg runtime_already_gone "$COLAB_SESSION")"
    fi
    rm -f "$DRIVE_CHOICE_FILE"
    log "$(msg usage_after_stop)"
    colab usage 2>/dev/null | sed 's/^/    /' || true
}
