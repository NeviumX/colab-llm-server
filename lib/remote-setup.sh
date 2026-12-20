#!/usr/bin/env bash
# Colab VM 上で実行される。手元の lib/common.sh が lib/messages.sh と連結して ssh の標準入力へ流し込む。
# 秘密の値 API_KEY はコマンドラインに出さないよう、流し込む本体の先頭に代入文として付けられる。
set -euo pipefail

EXIT_MARK='[colab-llm-server] server exited'
PORT_ERR_RE='already in use|address in use|eaddrinuse'
FORCE_RESTART="${FORCE_RESTART:-0}"
STATE_DIR="$STAGE_DIR/state"
BIN_DIR="$STAGE_DIR/bin"
LOCK_FILE="$STAGE_DIR/prepare.lock"
mkdir -p "$STAGE_DIR" "$STATE_DIR" "$VM_MODELS"
chmod 700 "$STATE_DIR"

rmsg() { echo "[remote] $(msg "$@")"; }

# API_KEY を権限 600 のファイルへ保存（空なら削除）
if [[ -n "${API_KEY:-}" ]]; then
    (umask 077 && printf '%s\n' "$API_KEY" > "$STATE_DIR/api-key")
else
    rm -f "$STATE_DIR/api-key"
fi

# 進行中や稼働中の早期判定（ロック取得前に確認）
if [[ "$FORCE_RESTART" != 2 ]]; then
    if curl -sf -m 5 "http://127.0.0.1:$REMOTE_PORT/health" >/dev/null 2>&1; then
        rmsg r_already_running
        exit 0
    fi
    if command -v tmux >/dev/null 2>&1 && tmux has-session -t "=$TMUX_SESSION" 2>/dev/null; then
        recent_tail="$(tail -n 40 "$REMOTE_LOG" 2>/dev/null || true)"
        if [[ "$FORCE_RESTART" != 1 ]] &&
           ! grep -qF "$EXIT_MARK" <<<"$recent_tail" &&
           ! grep -qiE "$PORT_ERR_RE" <<<"$recent_tail"; then
            rmsg r_in_progress
            exit 0
        fi
    fi
fi

# 同時に 2 つの起動準備が重ならないようロックする（tmux 起動時は 9>&- で閉じること）
exec 9>"$LOCK_FILE"
flock -w 1800 9

recent_log_tail="$(tail -n 40 "$REMOTE_LOG" 2>/dev/null || true)"
if [[ "$FORCE_RESTART" == 2 ]]; then
    rmsg r_restart
elif curl -sf -m 5 "http://127.0.0.1:$REMOTE_PORT/health" >/dev/null 2>&1; then
    rmsg r_already_running
    exit 0
elif command -v tmux >/dev/null 2>&1 && tmux has-session -t "=$TMUX_SESSION" 2>/dev/null; then
    if [[ "$FORCE_RESTART" == 1 ]]; then
        rmsg r_redo
    elif grep -qF "$EXIT_MARK" <<<"$recent_log_tail"; then
        rmsg r_prev_exited
    elif grep -qiE "$PORT_ERR_RE" <<<"$recent_log_tail"; then
        rmsg r_port_fail_restart "$REMOTE_PORT"
    else
        rmsg r_in_progress
        exit 0
    fi
fi

# ---- 必要な apt パッケージの確認（pipefail で SIGPIPE 誤判定しない形で調べる） ----
ensure_apt_packages() {
    local missing=() pkg
    command -v tmux >/dev/null 2>&1 || missing+=(tmux)
    command -v ss >/dev/null 2>&1 || missing+=(iproute2)
    command -v git >/dev/null 2>&1 || missing+=(git)
    if [[ -n "${APT_PACKAGES:-}" ]]; then
        local installed
        installed="$(dpkg-query -W -f='${Package}\n' 2>/dev/null || true)"
        # shellcheck disable=SC2086
        for pkg in $APT_PACKAGES; do
            grep -qxF "$pkg" <<<"$installed" || missing+=("$pkg")
        done
    fi
    if (( ${#missing[@]} > 0 )); then
        rmsg r_installing "${missing[*]}"
        apt-get -qq update >/dev/null
        DEBIAN_FRONTEND=noninteractive apt-get -qq install -y "${missing[@]}" >/dev/null
    fi
}
ensure_apt_packages

# ---- 前回のサーバープロセスを片付けてポートを空ける ----
under_managed() {
    [[ -n "$1" ]] || return 1
    [[ "$1" == "$STAGE_DIR" || "$1" == "$STAGE_DIR"/* || "$1" == "$VM_MODELS" || "$1" == "$VM_MODELS"/* ]]
}
is_managed_pid() {
    local cwd exe cmdline
    cwd="$(readlink "/proc/$1/cwd" 2>/dev/null || true)"
    exe="$(readlink "/proc/$1/exe" 2>/dev/null || true)"
    under_managed "$cwd" || under_managed "$exe" && return 0
    cmdline="$(tr '\0' ' ' < "/proc/$1/cmdline" 2>/dev/null || true)"
    [[ "$cmdline" == *"$STAGE_DIR/"* ]]
}
managed_pids() {
    local d p
    for d in /proc/[0-9]*; do
        p="${d#/proc/}"
        [[ "$p" == "$$" || "$p" == "$PPID" ]] && continue
        is_managed_pid "$p" && echo "$p"
    done
    return 0
}
port_pids() {
    ss -ltnpH "sport = :$1" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u || true
}
kill_and_wait() {
    local p alive i
    kill "$@" 2>/dev/null || true
    for i in $(seq 1 10); do
        alive=""
        for p in "$@"; do kill -0 "$p" 2>/dev/null && alive+="$p "; done
        [[ -z "$alive" ]] && return 0
        sleep 1
    done
    # shellcheck disable=SC2086
    kill -9 $alive 2>/dev/null || true
    sleep 1
}

tmux kill-session -t "=$TMUX_SESSION" 2>/dev/null || true
mapfile -t old_pids < <(managed_pids)
if (( ${#old_pids[@]} > 0 )); then
    rmsg r_stop_old "${old_pids[*]}"
    kill_and_wait "${old_pids[@]}"
fi

check_port_free() {
    local port="$1" p others=""
    local holders=()
    mapfile -t holders < <(port_pids "$port")
    if (( ${#holders[@]} > 0 )); then
        for p in "${holders[@]}"; do
            if is_managed_pid "$p"; then
                kill_and_wait "$p"
            else
                others+="  pid $p: $(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | cut -c1-120)"$'\n'
            fi
        done
        if [[ -n "$others" ]]; then
            rmsg r_port_other "$port"
            printf '%s' "$others"
            rmsg r_port_other_hint
            exit 3
        fi
    fi
}
check_port_free "$REMOTE_PORT"
[[ "$SERVER_MODE" == router ]] && check_port_free "$BACKEND_PORT"

# ---- 台帳の初期化・マージ ----
ACTIVE_LEDGER="$STATE_DIR/model-sources.json"
if [[ "$DRIVE_READY" == 1 && -n "$DRIVE_LEDGER" ]]; then
    mkdir -p "$(dirname "$DRIVE_LEDGER")"
    ACTIVE_LEDGER="$DRIVE_LEDGER"
fi
if [[ -f "$STATE_DIR/model-sources.local.json" ]]; then
    python3 "$STAGE_DIR/model_sources.py" merge \
        --into "$ACTIVE_LEDGER" --from "$STATE_DIR/model-sources.local.json" --lock "$STATE_DIR/ledger.lock"
fi
printf '%s' "$ACTIVE_LEDGER" > "$STATE_DIR/ledger-path"

# ---- llama-server バイナリの用意（Drive キャッシュ または 単一 SM ネイティブ高速ビルド） ----
resolve_llama_ref() {
    if [[ "$LLAMA_CPP_REF" != latest ]]; then
        printf '%s' "$LLAMA_CPP_REF"
        return 0
    fi
    local tag
    tag="$(git ls-remote --tags --refs "$LLAMA_CPP_REPO" 'refs/tags/b[0-9]*' 2>/dev/null |
           awk '{sub("refs/tags/", "", $2); print $2}' | sort -V | tail -n 1 || true)"
    if [[ -n "$tag" ]]; then
        printf '%s' "$tag"
        return 0
    fi
    tag="$(git ls-remote "$LLAMA_CPP_REPO" HEAD 2>/dev/null | awk 'NR==1 {print substr($1, 1, 12)}' || true)"
    printf '%s' "${tag:-HEAD}"
}

detect_gpu_sm() {
    local cap
    cap="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n 1 | tr -d '. \r\n' || true)"
    [[ "$cap" =~ ^[0-9]+$ ]] && printf '%s' "$cap" || printf 'cpu'
}

detect_cuda_ver() {
    local ver
    if command -v nvcc >/dev/null 2>&1; then
        ver="$(nvcc --version 2>/dev/null | sed -n 's/.*release \([0-9]*\.[0-9]*\).*/\1/p' | tail -n 1 | tr -d '.' || true)"
    fi
    printf '%s' "${ver:-none}"
}

detect_os_ver() {
    local ver=""
    if [[ -f /etc/os-release ]]; then
        # shellcheck disable=SC1091
        ver="$(. /etc/os-release && printf '%s' "${VERSION_ID:-linux}")"
    fi
    printf '%s' "${ver:-linux}" | tr -cd '0-9A-Za-z._-'
}

verify_llama_bin() {
    local dir="$1"
    [[ -x "$dir/llama-server" ]] || return 1
    LD_LIBRARY_PATH="$dir:${LD_LIBRARY_PATH:-}" "$dir/llama-server" --version >/dev/null 2>&1
}

ensure_llama_server() {
    local want_ref gpu_sm cuda_ver os_ver cache_key cache_tar
    # 同じランタイムで一度解決済みかつ LLAMA_CPP_REF 設定が変わっていなければ再利用
    if [[ -f "$STATE_DIR/llama-ref-cfg" && "$(cat "$STATE_DIR/llama-ref-cfg")" == "$LLAMA_CPP_REF" ]] &&
       [[ -f "$STATE_DIR/llama-ref" ]] && verify_llama_bin "$BIN_DIR"; then
        rmsg r_bin_ready "$(cat "$STATE_DIR/llama-ref")"
        return 0
    fi

    want_ref="$(resolve_llama_ref)"
    gpu_sm="$(detect_gpu_sm)"
    cuda_ver="$(detect_cuda_ver)"
    os_ver="$(detect_os_ver)"
    cache_key="${want_ref//\//_}-cuda${cuda_ver}-sm${gpu_sm}-os${os_ver}"
    cache_tar="$DRIVE_CACHE_BIN/$cache_key.tar.gz"

    if [[ -f "$STATE_DIR/llama-cache-key" && "$(cat "$STATE_DIR/llama-cache-key")" == "$cache_key" ]] &&
       verify_llama_bin "$BIN_DIR"; then
        printf '%s' "$LLAMA_CPP_REF" > "$STATE_DIR/llama-ref-cfg"
        rmsg r_bin_ready "$want_ref"
        return 0
    fi

    # 1. Google ドライブのバイナリキャッシュからの復元
    if [[ "$DRIVE_READY" == 1 && "$CACHE_BACKEND_DRIVE" == 1 && -f "$cache_tar" ]]; then
        rm -rf "$STAGE_DIR/bin.restore"
        mkdir -p "$STAGE_DIR/bin.restore"
        if tar -C "$STAGE_DIR/bin.restore" -xzf "$cache_tar" 2>/dev/null && verify_llama_bin "$STAGE_DIR/bin.restore"; then
            rm -rf "$BIN_DIR"
            mv "$STAGE_DIR/bin.restore" "$BIN_DIR"
            printf '%s' "$want_ref" > "$STATE_DIR/llama-ref"
            printf '%s' "$LLAMA_CPP_REF" > "$STATE_DIR/llama-ref-cfg"
            printf '%s' "$cache_key" > "$STATE_DIR/llama-cache-key"
            rmsg r_bin_from_cache "$cache_key"
            return 0
        fi
        rm -rf "$STAGE_DIR/bin.restore"
    fi

    # 2. 単一 GPU アーキテクチャ限定で高速ビルド
    local build_pkgs=()
    command -v cmake >/dev/null 2>&1 || build_pkgs+=(cmake)
    command -v ninja >/dev/null 2>&1 || build_pkgs+=(ninja-build)
    command -v g++ >/dev/null 2>&1 || build_pkgs+=(build-essential)
    if (( ${#build_pkgs[@]} > 0 )); then
        rmsg r_installing "${build_pkgs[*]}"
        apt-get -qq update >/dev/null
        DEBIAN_FRONTEND=noninteractive apt-get -qq install -y "${build_pkgs[@]}" >/dev/null
    fi

    rmsg r_bin_building "$want_ref" "$gpu_sm"
    local src_dir="$STAGE_DIR/build-src"
    rm -rf "$src_dir"
    if ! git clone --depth 1 --branch "$want_ref" "$LLAMA_CPP_REPO" "$src_dir" >/dev/null 2>&1; then
        git clone "$LLAMA_CPP_REPO" "$src_dir" >/dev/null 2>&1
        if [[ "$want_ref" != HEAD ]]; then
            git -C "$src_dir" checkout --detach "$want_ref" >/dev/null 2>&1
        fi
    fi

    local cmake_args=(
        -B "$src_dir/build" -S "$src_dir" -GNinja
        -DCMAKE_BUILD_TYPE=Release
        -DLLAMA_CURL=OFF
        -DLLAMA_BUILD_TESTS=OFF
        -DLLAMA_BUILD_EXAMPLES=OFF
    )
    if [[ "$cuda_ver" != none && "$gpu_sm" != cpu ]]; then
        cmake_args+=(-DGGML_CUDA=ON "-DCMAKE_CUDA_ARCHITECTURES=$gpu_sm")
    else
        cmake_args+=(-DGGML_CUDA=OFF)
    fi
    cmake "${cmake_args[@]}"
    cmake --build "$src_dir/build" --config Release --target llama-server -j "$(nproc)"

    rm -rf "$STAGE_DIR/bin.new"
    mkdir -p "$STAGE_DIR/bin.new"
    local server_bin=""
    for cand in "$src_dir/build/bin/llama-server" "$src_dir/build/llama-server"; do
        [[ -x "$cand" ]] && { server_bin="$cand"; break; }
    done
    [[ -n "$server_bin" ]] || { echo "[remote] llama-server binary not found after build" >&2; exit 1; }
    cp -a "$server_bin" "$STAGE_DIR/bin.new/llama-server"
    while IFS= read -r -d '' sofile; do
        cp -a "$sofile" "$STAGE_DIR/bin.new/"
    done < <(find "$src_dir/build" -maxdepth 3 \( -name 'libllama*.so*' -o -name 'libggml*.so*' -o -name 'libmtmd*.so*' \) -print0 2>/dev/null)

    verify_llama_bin "$STAGE_DIR/bin.new"
    rm -rf "$BIN_DIR" "$src_dir"
    mv "$STAGE_DIR/bin.new" "$BIN_DIR"
    printf '%s' "$want_ref" > "$STATE_DIR/llama-ref"
    printf '%s' "$LLAMA_CPP_REF" > "$STATE_DIR/llama-ref-cfg"
    printf '%s' "$cache_key" > "$STATE_DIR/llama-cache-key"

    if [[ "$DRIVE_READY" == 1 && "$CACHE_BACKEND_DRIVE" == 1 && -n "$DRIVE_CACHE_BIN" ]]; then
        mkdir -p "$DRIVE_CACHE_BIN"
        local tmp_tar="$DRIVE_CACHE_BIN/.${cache_key}.$$.part"
        if tar -C "$BIN_DIR" -czf "$tmp_tar" . && mv -f "$tmp_tar" "$cache_tar"; then
            rmsg r_bin_cached "$cache_key"
        else
            rm -f "$tmp_tar"
        fi
    fi
}

ensure_llama_server

# ---- tmux 内で起動するコマンドの組み立て ----
[[ -f "$REMOTE_LOG" ]] && mv -f "$REMOTE_LOG" "$REMOTE_LOG.prev"
rm -f "$STATE_DIR/preload.json"

DRIVE_MODELS_ARG=""
[[ "$DRIVE_READY" == 1 ]] && DRIVE_MODELS_ARG="$DRIVE_MODELS"

CATALOG_FLAGS=(--catalog "$STAGE_DIR/config/models.txt" --catalog "$STAGE_DIR/config/models.local.txt")
PRESET_FLAGS=(--preset "$STAGE_DIR/config/presets.ini" --preset "$STAGE_DIR/config/presets.local.ini")
COMMON_FETCH_ARGS=(
    --models "$VM_MODELS"
    --drive-models "$DRIVE_MODELS_ARG"
    --drive-folder "$DRIVE_FOLDER"
    --state "$STATE_DIR"
    --use-drive-api "$USE_DRIVE_API"
    --model-source "$MODEL_SOURCE"
    --cache-drive "$MODEL_CACHE_DRIVE"
    --auto-clean "$AUTO_CLEAN_VM_MODELS"
    "${CATALOG_FLAGS[@]}"
    "${PRESET_FLAGS[@]}"
)

RUNNER="$STATE_DIR/run-server.sh"
if [[ "$SERVER_MODE" == single ]]; then
    if [[ -z "$MODEL" && -z "$MODEL_REPO" ]]; then
        rmsg r_single_need_model
        exit 4
    fi
    cat > "$RUNNER" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export MSG_LANG=$(printf '%q' "$MSG_LANG")
export LD_LIBRARY_PATH=$(printf '%q' "$BIN_DIR"):\${LD_LIBRARY_PATH:-}
${LLM_EXTRA_RUNNER_ENV:-}
python3 $(printf '%q' "$STAGE_DIR/model_fetch.py") ensure $(printf '%q ' "${COMMON_FETCH_ARGS[@]}") \
    --spec $(printf '%q' "$MODEL") --repo $(printf '%q' "$MODEL_REPO") \
    --pattern $(printf '%q' "$MODEL_FILES") --revision $(printf '%q' "$MODEL_REVISION") \
    --mmproj $(printf '%q' "$MMPROJ") --json-out $(printf '%q' "$STATE_DIR/preload.json")

readarray -t META < <(python3 -c 'import json, sys; d=json.load(open(sys.argv[1])); print(d["id"]); print(d["model_path"]); print(d.get("mmproj_path","")); print("1" if d.get("direct_fuse") else "0")' $(printf '%q' "$STATE_DIR/preload.json"))
MID="\${META[0]}"
MPATH="\${META[1]}"
MM="\${META[2]}"
DIRECT="\${META[3]}"
ALIAS=$(printf '%q' "$MODEL_ALIAS")
[[ -n "\$ALIAS" ]] || ALIAS="\$MID"

ARGS=(
    --host 127.0.0.1 --port $(printf '%q' "$REMOTE_PORT")
    -m "\$MPATH" --alias "\$ALIAS"
    -c $(printf '%q' "$CONTEXT") -ngl $(printf '%q' "$GPU_LAYERS") -np $(printf '%q' "$PARALLEL")
)
[[ -n "\$MM" ]] && ARGS+=(--mmproj "\$MM")
[[ "\$DIRECT" == 1 ]] && ARGS+=(--no-mmap)
[[ -n $(printf '%q' "$FLASH_ATTN") ]] && ARGS+=(--flash-attn $(printf '%q' "$FLASH_ATTN"))
[[ -n $(printf '%q' "$KV_CACHE_K") ]] && ARGS+=(-ctk $(printf '%q' "$KV_CACHE_K"))
[[ -n $(printf '%q' "$KV_CACHE_V") ]] && ARGS+=(-ctv $(printf '%q' "$KV_CACHE_V"))
[[ $(printf '%q' "$JINJA") == 1 ]] && ARGS+=(--jinja)
[[ -n $(printf '%q' "$REASONING_FORMAT") ]] && ARGS+=(--reasoning-format $(printf '%q' "$REASONING_FORMAT"))
[[ -f $(printf '%q' "$STATE_DIR/api-key") ]] && ARGS+=(--api-key-file $(printf '%q' "$STATE_DIR/api-key"))
EOF
    if [[ -n "$SERVER_EXTRA_ARGS" ]]; then
        printf 'EXTRA=(%s)\nARGS+=("${EXTRA[@]}")\n' "$SERVER_EXTRA_ARGS" >> "$RUNNER"
    fi
    printf 'exec %q "${ARGS[@]}"\n' "$BIN_DIR/llama-server" >> "$RUNNER"
else
    cat > "$RUNNER" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export MSG_LANG=$(printf '%q' "$MSG_LANG")
export LD_LIBRARY_PATH=$(printf '%q' "$BIN_DIR"):\${LD_LIBRARY_PATH:-}
${LLM_EXTRA_RUNNER_ENV:-}
PRELOAD_ID=""
PRELOAD_JSON=""
if [[ -n $(printf '%q' "$MODEL") || -n $(printf '%q' "$MODEL_REPO") ]]; then
    PRELOAD_JSON=$(printf '%q' "$STATE_DIR/preload.json")
    python3 $(printf '%q' "$STAGE_DIR/model_fetch.py") ensure $(printf '%q ' "${COMMON_FETCH_ARGS[@]}") \
        --spec $(printf '%q' "$MODEL") --repo $(printf '%q' "$MODEL_REPO") \
        --pattern $(printf '%q' "$MODEL_FILES") --revision $(printf '%q' "$MODEL_REVISION") \
        --mmproj $(printf '%q' "$MMPROJ") --json-out "\$PRELOAD_JSON"
    PRELOAD_ID="\$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["id"])' "\$PRELOAD_JSON")"
fi
exec python3 $(printf '%q' "$STAGE_DIR/router_gateway.py") \
    --host 127.0.0.1 \
    --port $(printf '%q' "$REMOTE_PORT") \
    --backend-port $(printf '%q' "$BACKEND_PORT") \
    --llama-bin $(printf '%q' "$BIN_DIR/llama-server") \
    $(printf '%q ' "${COMMON_FETCH_ARGS[@]}") \
    --preload-id "\$PRELOAD_ID" \
    --preload-json "\$PRELOAD_JSON" \
    --models-max $(printf '%q' "$MODELS_MAX") \
    --context $(printf '%q' "$CONTEXT") \
    --gpu-layers $(printf '%q' "$GPU_LAYERS") \
    --parallel $(printf '%q' "$PARALLEL") \
    --flash-attn $(printf '%q' "$FLASH_ATTN") \
    --kv-cache-k $(printf '%q' "$KV_CACHE_K") \
    --kv-cache-v $(printf '%q' "$KV_CACHE_V") \
    --jinja $(printf '%q' "$JINJA") \
    --reasoning-format $(printf '%q' "$REASONING_FORMAT") \
    --extra-args $(printf '%q' "$SERVER_EXTRA_ARGS")
EOF
fi
chmod 700 "$RUNNER"

TMUX_CMD="bash $(printf '%q' "$RUNNER") 2>&1 | tee -a $(printf '%q' "$REMOTE_LOG"); echo $(printf '%q' "$EXIT_MARK") | tee -a $(printf '%q' "$REMOTE_LOG"); sleep infinity"
# prepare.lock の記述子 9 を tmux サーバーに引き継がせないよう 9>&- で閉じて起動する
tmux new-session -d -s "$TMUX_SESSION" bash -c "$TMUX_CMD" 9>&-

if [[ "$SERVER_MODE" == single ]]; then
    rmsg r_started_single "${MODEL:-$MODEL_REPO}" "$CONTEXT" "$REMOTE_PORT"
else
    rmsg r_started_router "$REMOTE_PORT" "$BACKEND_PORT" "${MODEL:-${MODEL_REPO:-$(msg r_preload_none)}}"
fi
