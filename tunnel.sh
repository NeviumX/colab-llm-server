#!/usr/bin/env bash
# Colab のランタイムが動いている状態で、閉じた SSH トンネルを張り直す。
# サーバーが停止していた場合は起動し直してからつなぐ。
source "$(dirname "$0")/lib/common.sh"

validate_local_config
require_cmds colab ssh curl ss tar python3
session_exists || die "$(msg runtime_missing_start "$COLAB_SESSION")"

if [[ -f "$DRIVE_CHOICE_FILE" && "$USE_DRIVE" == ask ]]; then
    USE_DRIVE="$(cat "$DRIVE_CHOICE_FILE")"
fi
detect_drive
send_drive_token || true

if ! remote_healthy; then
    warn "$(msg server_unresponsive_redo)"
    remote_start 0
    wait_healthy
fi

start_keepalive
run_tunnel_foreground
