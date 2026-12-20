#!/usr/bin/env bash
# Colab VM 上のサーバーログを表示し続ける。Ctrl+C で表示だけを終了する（サーバーは止まらない）。
source "$(dirname "$0")/lib/common.sh"

require_cmds colab ssh
session_exists || die "$(msg runtime_missing_start "$COLAB_SESSION")"
lines="${1:-200}"
rssh "tail -n $(quoted "$lines") -F $(quoted "$REMOTE_LOG") 2>/dev/null" | strip_controls
