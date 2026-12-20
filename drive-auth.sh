#!/usr/bin/env bash
# 自分の OAuth クライアントで Drive API（読み取り専用）を認可し直す、または取り消す。
#   ./drive-auth.sh          ブラウザで許可してトークンを手元に保存する。稼働中なら VM にも送る
#   ./drive-auth.sh revoke   Google に取り消しを頼み、手元と VM のトークンを消す
source "$(dirname "$0")/lib/common.sh"

require_cmds python3
if [[ "${1:-}" == revoke ]]; then
    drive_oauth revoke || exit 1
    if session_exists; then clear_drive_token; fi
    exit 0
fi

[[ -f "$(drive_client_file)" ]] || die "$(msg drive_api_need_client_mode "$DRIVE_OAUTH_CLIENT")"
log "$(msg drive_api_authorize)"
drive_oauth authorize <&3 || die "$(msg drive_api_auth_failed)"

if session_exists; then
    if [[ -f "$DRIVE_CHOICE_FILE" && "$USE_DRIVE" == ask ]]; then
        USE_DRIVE="$(cat "$DRIVE_CHOICE_FILE")"
    fi
    detect_drive
    if [[ "$DRIVE_READY" == 1 || "$USE_DRIVE" == api ]]; then
        USE_DRIVE_API=1
        if send_drive_token; then log "$(msg drive_api_sent)"; fi
    fi
else
    log "$(msg drive_api_not_running)"
fi
