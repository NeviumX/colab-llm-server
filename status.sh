#!/usr/bin/env bash
# ランタイム・GPU・LLM サーバー・ロード中モデル・トンネル・利用状況をまとめて表示する。
source "$(dirname "$0")/lib/common.sh"

require_cmds colab ssh curl python3

msg st_runtime "$COLAB_SESSION"; echo
if session_exists; then
    colab status -s "$COLAB_SESSION" | sed 's/^/    /'

    msg st_vm; echo
    rssh "nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader; free -h | sed -n 2p; df -h $(quoted "$VM_ROOT") | tail -n 1" \
        2>/dev/null | sed 's/^/    /' || echo "    $(msg st_ssh_fail)"

    if remote_healthy; then
        echo "    $(msg st_server_up "$SERVER_MODE")"
        models_raw="$(
            if [[ -n "$API_KEY" ]]; then
                printf 'header = "Authorization: Bearer %s"\n' "$API_KEY"
            fi | rssh "curl -sf -m 5 -K - http://127.0.0.1:$REMOTE_PORT/v1/models" 2>/dev/null || true
        )"
        if [[ -n "$models_raw" ]]; then
            summary="$(python3 - "$models_raw" "$(msg st_models_none)" <<'PYEOF'
import json, sys
none_label = sys.argv[2]
try:
    d = json.loads(sys.argv[1])
    items = d.get("data") or []
    total = len(items)
    loaded = []
    for m in items:
        st = m.get("status")
        val = st.get("value") if isinstance(st, dict) else st
        if val == "loaded" or (val is None and total == 1):
            loaded.append(m.get("id", "?"))
    print(f"{', '.join(loaded) if loaded else none_label}\t{total}")
except Exception:
    pass
PYEOF
)"
            if [[ -n "$summary" ]]; then
                IFS=$'\t' read -r loaded_txt total_txt <<<"$summary"
                echo "    $(msg st_models_summary "$loaded_txt" "$total_txt")"
            fi
        fi
    else
        echo "    $(msg st_server_down)"
    fi
else
    echo "    $(msg st_none)"
fi

msg st_tunnel "$LOCAL_PORT"; echo
if local_healthy; then echo "    $(msg st_connected)"; else echo "    $(msg st_disconnected)"; fi

msg st_units; echo
colab usage 2>/dev/null | sed 's/^/    /' || true
