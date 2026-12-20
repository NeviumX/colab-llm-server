#!/usr/bin/env bash
# Colab にランタイムを作り、LLM サーバーを起動して、手元に WebUI と OpenAI 互換 API をつなぐ。
# 途中で失敗しても、もう一度実行すれば済んだ手順は飛ばして続きから進む。
source "$(dirname "$0")/lib/common.sh"

parse_drive_flags "$@"
if (( ${#ARGS[@]} > 0 )) && [[ -n "${ARGS[0]}" ]]; then
    MODEL="${ARGS[0]}"
fi

main() {
    validate_local_config
    require_cmds colab ssh curl ss tar python3

    # すでに別ウィンドウでトンネルが稼働中ならブラウザと接続先を出して終わる
    local other
    other="$(cat "$TUNNEL_PID_FILE" 2>/dev/null || true)"
    if [[ -n "$other" && "$other" != "$$" ]] && kill -0 "$other" 2>/dev/null && local_healthy; then
        run_tunnel_foreground
        return 0
    fi

    if [[ -f "$DRIVE_CHOICE_FILE" ]] && session_exists && [[ "$USE_DRIVE" == ask ]]; then
        USE_DRIVE="$(cat "$DRIVE_CHOICE_FILE")"
    else
        decide_drive
    fi
    ensure_drive_api_local

    log "$(msg units_left)"
    colab usage 2>/dev/null | sed 's/^/    /' || true

    # 1. ランタイム
    if session_exists; then
        log "$(msg runtime_exists "$COLAB_SESSION")"
    else
        local new_args=(-s "$COLAB_SESSION" --gpu "$GPU")
        [[ "$HIGH_MEM" == 1 ]] && new_args+=(--high-mem)
        stop_master
        log "$(msg runtime_creating "colab new ${new_args[*]}")"
        colab new "${new_args[@]}" || die "$(msg runtime_create_failed "$GPU")"
    fi

    # 2. SSH・GPU・Google ドライブ
    log "$(msg ssh_connecting)"
    wait_ssh
    check_gpu
    ensure_drive
    ensure_drive_api
    upload_files

    # 3. モデル選択とサーバー起動
    if ! remote_healthy; then
        select_model_if_needed
        log "$(msg preparing)"
        remote_start 0
        log "$(msg waiting_start)"
        wait_healthy
        record_interactive_url_if_any
        pull_ledger || true
    fi
    log "$(msg started)"

    # 4. カーネル維持 & トンネル・監視
    start_keepalive
    run_tunnel_foreground
}

main
