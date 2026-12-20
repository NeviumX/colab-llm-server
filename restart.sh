#!/usr/bin/env bash
# config.local.env や引数を変えたあとに、ランタイムとバイナリ・取得済みモデルを残したまま LLM サーバーを起動し直す。
source "$(dirname "$0")/lib/common.sh"

parse_drive_flags "$@"
if (( ${#ARGS[@]} > 0 )) && [[ -n "${ARGS[0]}" ]]; then
    MODEL="${ARGS[0]}"
fi

validate_local_config
require_cmds colab ssh curl ss tar python3
session_exists || die "$(msg runtime_missing_start "$COLAB_SESSION")"

if [[ -f "$DRIVE_CHOICE_FILE" && "$USE_DRIVE" == ask ]]; then
    USE_DRIVE="$(cat "$DRIVE_CHOICE_FILE")"
fi

if [[ -f "$TUNNEL_PID_FILE" ]]; then
    log "$(msg rs_closing_window)"
    stop_tunnel
fi

detect_drive
send_drive_token || true
upload_files

if [[ "$SERVER_MODE" == single && -z "$MODEL" && -z "$MODEL_REPO" ]]; then
    select_model_if_needed
fi

log "$(msg rs_restarting)"
remote_start 2
log "$(msg rs_waiting)"
wait_healthy
record_interactive_url_if_any
pull_ledger || true
log "$(msg started)"

start_keepalive
run_tunnel_foreground
