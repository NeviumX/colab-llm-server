#!/usr/bin/env bash
# モデルをランタイムにダウンロードする。ランタイムが無ければ作るところから行う。
#   ./model-download.sh                                         URL / hf:repo:quant と保存先を対話で尋ねる
#   ./model-download.sh SPEC [SPEC ...] [--to-drive] [--load]   指定したモデルをダウンロードする（--load で VRAM にもロード）
source "$(dirname "$0")/lib/common.sh"

parse_drive_flags "$@"
specs=()
to_drive=0
load_after=0
for a in ${ARGS[@]+"${ARGS[@]}"}; do
    case "$a" in
        --to-drive) to_drive=1 ;;
        --load) load_after=1 ;;
        *) specs+=("$a") ;;
    esac
done
[[ "$to_drive" == 1 ]] && USE_DRIVE=1

validate_local_config
require_cmds colab ssh curl tar python3

if session_exists; then
    if [[ -f "$DRIVE_CHOICE_FILE" && "$USE_DRIVE" == ask ]]; then
        USE_DRIVE="$(cat "$DRIVE_CHOICE_FILE")"
    fi
    detect_drive
    if [[ "$to_drive" == 1 && "$DRIVE_READY" != 1 ]]; then
        ensure_drive
    fi
    ensure_drive_api
    upload_files
else
    decide_drive
    ensure_drive_api_local
    ensure_runtime
    ensure_drive
    ensure_drive_api
    upload_files
fi

interactive_added=0
if (( ${#specs[@]} == 0 )); then
    while true; do
        ask "$(msg model_url_prompt)" || exit 1
        spec="${REPLY#"${REPLY%%[![:space:]]*}"}"
        spec="${spec%"${spec##*[![:space:]]}"}"
        [[ -n "$spec" ]] && break
    done
    specs=("$spec")
    interactive_added=1
    if [[ "$DRIVE_READY" == 1 ]]; then
        msg md_where; echo
        ask "$(msg md_where_prompt)" || exit 1
        [[ "${REPLY:-2}" == 1 ]] || to_drive=1
    else
        log "$(msg md_no_drive)"
    fi
fi

[[ "$to_drive" == 1 && "$DRIVE_READY" != 1 ]] && die "$(msg md_drive_needed)"

drive_arg=""
[[ "$DRIVE_READY" == 1 ]] && drive_arg="$DRIVE_MODELS"
extra_flags=()
[[ "$to_drive" == 1 ]] && extra_flags+=(--to-drive)

for spec in "${specs[@]}"; do
    log "$(msg md_starting "$spec")"
    tokens_json | rssh "${LLM_EXTRA_RUNNER_ENV:-} MSG_LANG=$MSG_LANG python3 $(quoted "$STAGE_DIR/model_fetch.py") download \
        --models $(quoted "$VM_MODELS") --drive-models $(quoted "$drive_arg") \
        --drive-folder $(quoted "$DRIVE_FOLDER") --state $(quoted "$STAGE_DIR/state") \
        --use-drive-api $(quoted "$USE_DRIVE_API") --model-source $(quoted "$MODEL_SOURCE") \
        --cache-drive $(quoted "$MODEL_CACHE_DRIVE") --auto-clean $(quoted "$AUTO_CLEAN_VM_MODELS") \
        --catalog $(quoted "$STAGE_DIR/config/models.txt") --catalog $(quoted "$STAGE_DIR/config/models.local.txt") \
        --preset $(quoted "$STAGE_DIR/config/presets.ini") --preset $(quoted "$STAGE_DIR/config/presets.local.ini") \
        --spec $(quoted "$spec") ${extra_flags[*]+"${extra_flags[*]@Q}"} --tokens-stdin" 2>&1 | strip_controls ||
        die "$(msg md_failed)"
    if [[ "$interactive_added" == 1 && ( "$spec" == https://* || "$spec" == hf:* ) ]]; then
        python3 "$ROOT/lib/model_sources.py" append-catalog \
            --file "$CONFIG_DIR/models.local.txt" --source "$spec" || true
    fi
done

upload_files
pull_ledger || true

# Router モードでサーバーが稼働中なら、再起動なしで即座に認識（--load 指定時は VRAM へロード）させる
if [[ "$SERVER_MODE" == router ]] && remote_healthy; then
    last_spec="${specs[$((${#specs[@]} - 1))]}"
    refresh_body='{}'
    if [[ "$load_after" == 1 ]]; then
        refresh_body="$(python3 -c 'import json, sys; print(json.dumps({"load": sys.argv[1]}))' "$last_spec")"
    fi
    {
        [[ -n "$API_KEY" ]] && printf 'header = "Authorization: Bearer %s"\n' "$API_KEY"
        printf 'header = "Content-Type: application/json"\n'
    } | rssh "curl -sf -m 15 -X POST -K - -d $(quoted "$refresh_body") http://127.0.0.1:$REMOTE_PORT/internal/refresh >/dev/null" \
        2>/dev/null || true
fi

log "$(msg md_done)"
