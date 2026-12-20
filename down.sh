#!/usr/bin/env bash
# トンネルを切り、Drive の書き込みを確定してから Colab のランタイムを削除する。課金が止まる。
source "$(dirname "$0")/lib/common.sh"

require_cmds colab
teardown_runtime
