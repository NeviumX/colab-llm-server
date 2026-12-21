#!/usr/bin/env bash
# スクリプトが表示する文章を日本語と英語でまとめたファイル。
# `msg キー 引数...` で選ばれた言語の文章を返す（改行なし）。

_detect_msg_lang() {
    local v ui
    case "${LLM_COLAB_LANG:-}" in
        ja|en) echo "$LLM_COLAB_LANG"; return ;;
    esac
    for v in "${LC_ALL:-}" "${LC_MESSAGES:-}" "${LANG:-}"; do
        [[ -n "$v" ]] || continue
        case "$v" in
            ja*) echo ja; return ;;
            C|C.*|POSIX|POSIX.*) break ;;
            *) echo en; return ;;
        esac
    done
    if [[ -n "${WSL_DISTRO_NAME:-}" ]] && command -v powershell.exe >/dev/null 2>&1; then
        ui="$(cd /mnt/c 2>/dev/null || true; powershell.exe -NoProfile -NonInteractive -Command \
            '[Globalization.CultureInfo]::CurrentUICulture.TwoLetterISOLanguageName' 2>/dev/null | tr -d '\r\n ')"
        if [[ "$ui" == ja ]]; then echo ja; return; fi
    fi
    echo en
}
MSG_LANG="${MSG_LANG:-$(_detect_msg_lang)}"

declare -A _MSG_JA=() _MSG_EN=()
_m() { _MSG_JA[$1]="$2"; _MSG_EN[$1]="$3"; }

msg() {
    local key="$1" fmt
    shift
    if [[ "$MSG_LANG" == ja ]]; then fmt="${_MSG_JA[$key]-}"; else fmt="${_MSG_EN[$key]-}"; fi
    [[ -n "$fmt" ]] || fmt="[$key]"
    # shellcheck disable=SC2059
    printf "$fmt" "$@"
}

# ===== 共通 =====
_m cmd_missing \
    "%s が見つかりません。先に setup-wsl.bat を実行してください。" \
    "%s not found. Run setup-wsl.bat first."
_m bad_choice \
    "設定 %s の値 '%s' は無効です（有効な値: %s）。" \
    "Invalid value '%s' for %s (valid choices: %s)."
_m bad_positive_int \
    "設定 %s の値 '%s' は 1 以上の整数にしてください。" \
    "Setting %s ('%s') must be an integer >= 1."
_m no_runtime_skip_ssh \
    "ランタイム %s が存在しないため、SSH 接続をスキップします。" \
    "Runtime %s does not exist; skipping SSH."
_m runtime_missing_start \
    "ランタイム %s が見つかりません。start.bat または ./up.sh で起動してください。" \
    "Runtime %s not found. Start it with start.bat or ./up.sh."
_m ssh_busy_429 \
    "別の colab ssh が接続中です（HTTP 429）。手動の colab ssh を閉じてください（%s/6）。" \
    "Another colab ssh session is connected (HTTP 429). Close it to proceed (attempt %s/6)."
_m ssh_waiting \
    "SSH 接続を待機しています（%s/6）..." \
    "Waiting for SSH connection (attempt %s/6)..."
_m ssh_failed \
    "SSH 接続に失敗しました。config/ssh_config を確認し、./ssh.sh -v true で詳細を確認してください。" \
    "SSH connection failed. Check config/ssh_config and run ./ssh.sh -v true for details."
_m ssh_no_response \
    "SSH の応答待機中..." \
    "Waiting for SSH response..."
_m upload_failed \
    "Colab VM へのファイル転送に失敗しました。" \
    "Failed to transfer files to the Colab VM."
_m token_invalid \
    "%s に使用できない文字が含まれているため送信をスキップします。" \
    "Skipping %s because it contains invalid characters."
_m token_upload_failed \
    "トークンの Colab VM への転送に失敗しました。" \
    "Failed to transfer tokens to the Colab VM."
_m ledger_upload_failed \
    "モデル台帳の転送に失敗しました。" \
    "Failed to upload model ledger."
_m ledger_pull_failed \
    "モデル台帳の同期に失敗しました。" \
    "Failed to sync model ledger."

# ===== ランタイム・GPU =====
_m units_left \
    "Colab の利用状況:" \
    "Colab usage:"
_m runtime_exists \
    "既存のランタイム %s を使用します。" \
    "Using existing runtime %s."
_m runtime_creating \
    "ランタイムを作成しています: %s" \
    "Creating runtime: %s"
_m runtime_create_failed \
    "ランタイムの作成に失敗しました（GPU=%s）。空きが出るまで自動リトライする場合は config.local.env に RETRY_UNTIL_ASSIGNED=1 を設定してください。" \
    "Failed to create runtime (GPU=%s). Set RETRY_UNTIL_ASSIGNED=1 in config.local.env to retry automatically until a GPU is available."
_m runtime_retry_wait \
    "GPU (%s) のランタイムを確保できませんでした（試行 #%s）。%s 秒後に再試行します...（Ctrl+C で中止）" \
    "Could not allocate GPU (%s) runtime (attempt #%s). Retrying in %s seconds... (Ctrl+C to abort)"
_m runtime_assigned_after_retry \
    "試行 #%s でランタイムを確保しました！" \
    "Runtime allocated on attempt #%s!"
_m gpu_mismatch_retrying \
    "割り当て GPU が条件と異なるため、ランタイムを停止して %s 秒後に取り直します..." \
    "Stopping mismatched runtime and retrying in %s seconds..."
_m ssh_connecting \
    "ランタイムへ SSH で接続しています..." \
    "Connecting to runtime via SSH..."
_m gpu_line \
    "割り当て GPU: %s" \
    "Assigned GPU: %s"
_m gpu_unknown \
    "不明（GPU が検出されませんでした）" \
    "unknown (no GPU detected)"
_m gpu_mismatch \
    "期待した GPU（%s）と一致しません。" \
    "Assigned GPU does not match expected pattern (%s)."
_m gpu_continue_prompt \
    "このまま続行しますか？ [y/N] " \
    "Continue anyway? [y/N] "
_m stopping_to_save \
    "コンピューティングユニットの消費を防ぐため、ランタイムを停止します..." \
    "Stopping runtime to avoid spending compute units..."
_m gpu_aborted \
    "GPU が一致しなかったため中止しました。" \
    "Aborted due to GPU mismatch."

# ===== Google ドライブ & Drive API =====
_m drive_ask \
    "Google ドライブを使用しますか？（GGUF モデルの読込・バイナリキャッシュに使用） [Y/n] " \
    "Use Google Drive (for loading GGUF models and caching binaries)? [Y/n] "
_m drive_already \
    "Google ドライブはマウント済みです。" \
    "Google Drive is already mounted."
_m drive_mounting \
    "Google ドライブをマウントします。認可ページが開いたら 2 分以内に許可し、Enter を押してください..." \
    "Mounting Google Drive. Grant access in your browser within 2 minutes, then press Enter..."
_m drive_ready \
    "Google ドライブを接続しました（%s）。" \
    "Google Drive connected (%s)."
_m drive_failed \
    "Google ドライブのマウントに失敗しました。ランタイム内のディスクのみで続行します。" \
    "Failed to mount Google Drive. Continuing without Drive mount."
_m drive_flushing \
    "Google ドライブへの書き込みを確定しています..." \
    "Flushing Google Drive writes..."
_m drive_flushed \
    "Google ドライブを安全にアンマウントしました。" \
    "Google Drive flushed and unmounted."
_m drive_flush_failed \
    "Google ドライブのアンマウント確認に失敗しました。" \
    "Could not verify Google Drive unmount."
_m drive_api_no_client \
    "Drive API クライアント（%s）は未配置です（必要な場合は配置すると並列ダウンロードが有効になります）。" \
    "Drive API client (%s) not found (optional: add it to enable fast parallel downloads)."
_m drive_api_need_client_mode \
    "USE_DRIVE=api には OAuth クライアント設定ファイルが必要です: %s" \
    "USE_DRIVE=api requires an OAuth client file at: %s"
_m drive_api_authorize \
    "Drive API（読み取り専用）を認可します..." \
    "Authorizing Drive API (read-only)..."
_m drive_api_reauthorize \
    "Drive API のトークンが無効になったため、再認可します..." \
    "Drive API token expired or revoked; re-authorizing..."
_m drive_api_auth_failed \
    "Drive API の認可に失敗しました。" \
    "Drive API authorization failed."
_m drive_api_token_failed \
    "Drive API のアクセストークン取得に失敗しました。" \
    "Failed to obtain Drive API access token."
_m drive_api_send_failed \
    "Drive API トークンの VM への送信に失敗しました。" \
    "Failed to send Drive API token to VM."
_m drive_api_sent \
    "Drive API のアクセストークンをランタイムへ送信しました。" \
    "Sent Drive API access token to runtime."
_m drive_api_not_running \
    "ランタイムは起動していません。次回起動時にこのトークンを使用します。" \
    "Runtime is not running. The saved token will be used on next start."

# ===== モデル選択・ダウンロード =====
_m model_list_header \
    "利用可能なモデル:" \
    "Available models:"
_m model_pick_router \
    "最初にロードするモデル番号を選んでください（Enter=初期ロードなしで即起動 / u=URL入力）: " \
    "Select model number to preload (Enter=start without preload / u=enter URL): "
_m model_pick_single \
    "起動するモデル番号を選んでください（1-%s / u=URL入力）: " \
    "Select model number to start (1-%s / u=enter URL): "
_m model_none_router \
    "登録済みのモデルはまだありません。URL / hf:owner/repo:quant を入力（Enter で空のまま起動）: " \
    "No models found yet. Enter a URL or hf:owner/repo:quant (or press Enter to start empty): "
_m model_url_prompt \
    "モデルの URL または hf:<owner>/<repo>:<量子化名> を入力してください: " \
    "Enter model URL or hf:<owner>/<repo>:<quant>: "
_m model_bad_selection \
    "番号が正しくありません。" \
    "Invalid selection."
_m md_where \
    "保存先: 1) ランタイムのみ  2) ランタイムと Google ドライブ [既定: 2]" \
    "Destination: 1) Runtime only  2) Runtime and Google Drive [default: 2]"
_m md_where_prompt \
    "番号を選んでください [1/2]: " \
    "Select destination [1/2]: "
_m md_no_drive \
    "Google ドライブがマウントされていないため、ランタイムにのみ保存します。" \
    "Google Drive is not mounted; saving to runtime only."
_m md_drive_needed \
    "--to-drive を使うには Google ドライブへのマウントが必要です。" \
    "Google Drive must be mounted to use --to-drive."
_m md_starting \
    "モデルを取得しています: %s" \
    "Fetching model: %s"
_m md_failed \
    "モデルの取得に失敗しました。" \
    "Failed to fetch model."
_m md_done \
    "モデルの取得が完了しました。" \
    "Model download complete."

# ===== サーバー準備・起動・監視 =====
_m preparing \
    "Colab VM 上で LLM サーバーを準備しています..." \
    "Preparing LLM server on Colab VM..."
_m waiting_start \
    "サーバーの起動完了を待っています（初回はビルドやモデルの取得に数分かかります）..." \
    "Waiting for server to become healthy (first run may take a few minutes to build/fetch)..."
_m started \
    "LLM サーバーが起動しました。" \
    "LLM server is healthy."
_m why_port_in_use \
    "VM 側のポート %s が使用中です" \
    "Remote port %s is already in use"
_m why_exited \
    "サーバープロセスが終了しました" \
    "Server process exited"
_m why_not_running \
    "tmux セッションが見つかりません" \
    "tmux session is not running"
_m retry_setup \
    "%s。再試行します（%s/%s）..." \
    "%s. Retrying (%s/%s)..."
_m retry_exhausted \
    "%s。%s 回再試行しましたが起動できませんでした。./logs.sh でログを確認してください。" \
    "%s. Failed after %s retries. Check ./logs.sh for details."
_m start_timeout \
    "%s 分以内に起動が完了しませんでした。./logs.sh で状況を確認してください。" \
    "Server did not become healthy within %s minutes. Check ./logs.sh."
_m tunnel_already \
    "すでに別のウィンドウでトンネルが接続されています。" \
    "SSH tunnel is already active in another window."
_m local_port_busy \
    "手元のポート %s は別のプログラムが使用中です。config.local.env で LOCAL_PORT を変更してください。" \
    "Local port %s is already in use. Change LOCAL_PORT in config.local.env."
_m tunnel_failed \
    "SSH ポート転送の開始に失敗しました。" \
    "Failed to open SSH port forwarding."
_m tunnel_unreachable \
    "トンネル越しにサーバーへ接続できませんでした。" \
    "Could not reach server through the SSH tunnel."
_m ready \
    "接続の準備ができました！" \
    "Ready!"
_m ep_webui \
    "チャット WebUI    : %s" \
    "Chat WebUI        : %s"
_m ep_openai \
    "OpenAI 互換 API   : %s" \
    "OpenAI API        : %s"
_m ep_anthropic \
    "Anthropic 互換 API: %s" \
    "Anthropic API     : %s"
_m ep_mode \
    "動作モード        : %s" \
    "Server Mode       : %s"
_m ep_apikey \
    "API キー          : %s" \
    "API Key           : %s"
_m ep_apikey_unset \
    "なし（任意の文字列で接続可）" \
    "none (any string accepted)"
_m tunnel_hold \
    "使っている間はこのウィンドウを開いたままにしてください。閉じるだけでは課金は止まりません。終了時は stop.bat を使います。" \
    "Keep this window open while using the API (closing only disconnects the tunnel; run stop.bat to stop billing)."
_m tunnel_closed \
    "SSH トンネルを閉じました。ランタイムが動いている間は課金が続きます（停止は stop.bat）。" \
    "SSH tunnel closed. Runtime remains active and billed until you run stop.bat."
_m runtime_stopped \
    "ランタイム %s が停止したため、トンネルを終了します。" \
    "Runtime %s has stopped; closing tunnel."
_m tunnel_stuck \
    "トンネルの応答が途切れたため、転送を張り直します..." \
    "Tunnel became unresponsive; re-establishing port forward..."
_m relink_retry_later \
    "転送の張り直しに失敗しました。次の周期で再試行します。" \
    "Failed to re-establish port forward; will retry."
_m server_down_recovering \
    "Colab 側のサーバーが停止していたため、再起動します..." \
    "Remote LLM server stopped; restarting..."
_m server_unresponsive_redo \
    "サーバーが応答しないため、再起動してからつなぎます..." \
    "Server is not responding; restarting before opening tunnel..."
_m recovered \
    "復旧しました。" \
    "Recovered."

# ===== restart / down / status =====
_m rs_closing_window \
    "既存のトンネル保持ウィンドウを閉じて引き継ぎます..." \
    "Closing existing tunnel window to take over..."
_m rs_restarting \
    "新しい設定で LLM サーバーを起動し直しています..." \
    "Restarting LLM server with updated settings..."
_m rs_waiting \
    "再起動の完了を待っています..." \
    "Waiting for restarted server..."
_m closing_tunnel \
    "SSH トンネルを閉じています..." \
    "Closing SSH tunnel..."
_m stopping_runtime \
    "ランタイム %s を削除しています..." \
    "Stopping and deleting runtime %s..."
_m runtime_already_gone \
    "ランタイム %s はすでに削除されています。" \
    "Runtime %s is already stopped."
_m usage_after_stop \
    "停止後の利用状況:" \
    "Colab usage after stop:"
_m st_runtime \
    "■ ランタイム (%s)" \
    "Runtime (%s):"
_m st_none \
    "起動していません" \
    "Not running"
_m st_vm \
    "■ VM リソース・サーバー状態" \
    "VM resources & server:"
_m st_ssh_fail \
    "SSH で取得できませんでした" \
    "Could not query via SSH"
_m st_server_up \
    "LLM サーバー: 稼働中（モード: %s）" \
    "LLM server: healthy (mode: %s)"
_m st_server_down \
    "LLM サーバー: 停止または起動処理中" \
    "LLM server: down or starting"
_m st_models_summary \
    "ロード中モデル: %s / 利用可能モデル数: %s" \
    "Loaded model(s): %s / Available models: %s"
_m st_models_none \
    "なし（待機中）" \
    "none (idle)"
_m st_tunnel \
    "■ ローカルトンネル (http://localhost:%s)" \
    "Local tunnel (http://localhost:%s):"
_m st_connected \
    "接続中（応答あり）" \
    "Connected (healthy)"
_m st_disconnected \
    "未接続" \
    "Disconnected"
_m st_units \
    "■ Colab 利用状況" \
    "Colab usage:"

# ===== setup-wsl =====
_m sw_apt \
    "WSL に必要なパッケージをインストールしています..." \
    "Installing required packages in WSL..."
_m sw_uv \
    "uv を確認・インストールしています..." \
    "Checking/installing uv..."
_m sw_colab \
    "google-colab-cli をインストール・更新しています..." \
    "Installing/updating google-colab-cli..."
_m sw_key \
    "SSH 鍵を確認しています..." \
    "Checking SSH key..."
_m sw_key_exists \
    "~/.ssh/id_ed25519 はすでに存在します。" \
    "~/.ssh/id_ed25519 already exists."
_m sw_done \
    "WSL の準備が完了しました。初回は WSL で 'colab usage' を実行して Google アカウントを認証してください。" \
    "WSL setup complete. Run 'colab usage' in WSL once to authenticate your Google account."

# ===== VM (remote-setup.sh) =====
_m r_already_running \
    "LLM サーバーはすでに起動しています。" \
    "LLM server is already running."
_m r_in_progress \
    "セットアップ・起動が進行中です。完了を待ちます..." \
    "Setup is already in progress; waiting..."
_m r_restart \
    "LLM サーバーを再起動します..." \
    "Restarting LLM server..."
_m r_redo \
    "前回の起動処理をやり直します..." \
    "Retrying server startup..."
_m r_prev_exited \
    "前回のサーバープロセスが終了していたため、起動し直します..." \
    "Previous server process exited; starting again..."
_m r_port_fail_restart \
    "前回ポート %s の競合が発生していたため、片付けて再起動します..." \
    "Previous run hit a conflict on port %s; cleaning up and restarting..."
_m r_installing \
    "パッケージをインストールしています: %s" \
    "Installing packages: %s"
_m r_stop_old \
    "前回のサーバープロセスを停止しています（PID: %s）..." \
    "Stopping previous server processes (PID: %s)..."
_m r_port_other \
    "ポート %s は別のプロセスが使用しているため中止します:" \
    "Port %s is held by another process; aborting:"
_m r_port_other_hint \
    "config/config.local.env で REMOTE_PORT / BACKEND_PORT を別の番号に変更してください。" \
    "Change REMOTE_PORT / BACKEND_PORT in config/config.local.env."
_m r_bin_ready \
    "llama-server は準備済みです（%s）。" \
    "llama-server binary is already prepared (%s)."
_m r_bin_from_cache \
    "Google ドライブのキャッシュから llama-server を復元しました（%s）。" \
    "Restored llama-server binary from Google Drive cache (%s)."
_m r_bin_building \
    "llama-server をビルドしています（版: %s、GPU SM: %s）。初回は 2〜3 分かかります..." \
    "Building llama-server (ref: %s, GPU SM: %s). First build takes 2-3 minutes..."
_m r_bin_cached \
    "ビルドした llama-server を Google ドライブにキャッシュしました（%s）。" \
    "Cached built llama-server binary to Google Drive (%s)."
_m r_started_router \
    "Router モードで起動を開始しました（ポート: %s -> %s、初期モデル: %s）。" \
    "Started in Router mode (port: %s -> %s, preload: %s)."
_m r_started_single \
    "単一モデルモードで起動を開始しました（モデル: %s、コンテキスト: %s、ポート: %s）。" \
    "Started in single-model mode (model: %s, context: %s, port: %s)."
_m r_preload_none \
    "なし（待機）" \
    "none (on-demand)"
_m r_single_need_model \
    "SERVER_MODE=single では MODEL の指定が必要です。" \
    "MODEL must be specified when SERVER_MODE=single."
