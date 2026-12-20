#!/usr/bin/env bash
# 共有 SSH 接続に相乗りして Colab VM に入る。引数があればそのコマンドを実行する。
source "$(dirname "$0")/lib/common.sh"

require_cmds colab ssh
session_exists || die "$(msg runtime_missing_start "$COLAB_SESSION")"
ensure_master
exec ssh "${SSH_OPTS[@]}" "$SSH_HOST" "$@" <&3
