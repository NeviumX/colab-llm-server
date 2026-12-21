# colab-llm-server

[English](README.md)

Google Colab の GPU ランタイム上で任意の GGUF モデル（[llama.cpp](https://github.com/ggml-org/llama.cpp) `llama-server`）を動かし、Windows から **OpenAI 互換 API** および **チャット WebUI** として使うためのツールです。

WSL 上の [Colab CLI](https://github.com/googlecolab/google-colab-cli) と SSH ポート転送を使うため、API をインターネットに公開しません。Router モードに対応しており、LM Studio のように手元のクライアントや WebUI からサーバーを再起動せずにモデルを自由に切り替えられます。

## 必要なもの

- Windows 10 または 11 と、WSL2 の Ubuntu
- GPU を使える Colab の有料プラン
- Google アカウント

## 準備

1. `setup-wsl.bat` を実行します。WSL に必要なツールと `google-colab-cli` が入ります。
2. WSL で次のコマンドを実行し、表示に従って Google アカウントを認証します。

```bash
colab usage
```

設定は `config/config.env` にあります。変えたい値は、同じフォルダーに `config/config.local.env` を作って書きます。`config.env` を書き換えずに上書きできます。

```bash
# config/config.local.env
GPU=A100
CONTEXT=32768
KV_CACHE_K=q8_0
KV_CACHE_V=q8_0
```

よく変える設定は次のとおりです。

| 設定 | 意味 | 既定値 |
|---|---|---|
| `GPU` | 使う GPU。`T4`、`L4`、`G4`、`H100`、`A100` | `L4` |
| `RETRY_UNTIL_ASSIGNED` | 1 にすると、GPU ランタイムを確保できるまでリトライを無制限に繰り返す | `0` |
| `RETRY_INTERVAL_SEC` | ランタイム確保をリトライする間隔の秒数 | `30` |
| `USE_DRIVE` | Google ドライブの使い方。`ask`、`1`（マウント+API）、`api`（APIのみ）、`0` | `ask` |
| `SERVER_MODE` | `router`（クライアントからモデル切替可）または `single`（単一モデル固定） | `router` |
| `MODEL` | 起動時にロードするモデル。空なら一覧から選択（Enter で未ロード即起動） | 空 |
| `CONTEXT` | 既定のコンテキスト長 | `16384` |
| `KV_CACHE_K` / `KV_CACHE_V` | KV キャッシュの量子化（`f16`、`q8_0`、`q4_0` など） | `f16` |
| `OPEN_BROWSER` | 1 なら起動完了時にブラウザで WebUI を開く | `1` |

## 使い方

どの操作も、Windows の `.bat` と WSL の `.sh` の組になっています。

| 操作 | Windows | WSL |
|---|---|---|
| ランタイムを作って LLM サーバーを起動し、トンネルを開く | `start.bat` | `./up.sh` |
| 設定やモデルを変えてサーバーだけ起動し直す | `restart.bat` | `./restart.sh` |
| 閉じたトンネルをつなぎ直す | `tunnel.bat` | `./tunnel.sh` |
| ランタイムを削除する（課金停止） | `stop.bat` | `./down.sh` |
| モデルをダウンロードする | `model-download.bat` | `./model-download.sh` |
| Drive API を認可し直す・取り消す | `drive-auth.bat` | `./drive-auth.sh` / `./drive-auth.sh revoke` |
| 状態を見る | `status.bat` | `./status.sh` |
| ログを表示する | `logs.bat` | `./logs.sh` |
| VM に入る | `ssh.bat` | `./ssh.sh` |

起動後の接続先（既定ポート `8080` の場合）:

- チャット WebUI: `http://localhost:8080`
- OpenAI 互換 API: `http://localhost:8080/v1`
- Anthropic 互換 API: `http://localhost:8080/v1/messages`

> [!IMPORTANT]
> `start.bat` のウィンドウを閉じてもランタイムは動き続け、そのあいだ課金されます。使い終わったら必ず `stop.bat` で削除してください。

## モデルの使い方と Router モード

### クライアントからのモデル切り替え（Router モード）

既定の `SERVER_MODE=router` では、次の場所にあるモデルがすべて `/v1/models`（および WebUI 右上のモデル一覧）に統合して表示されます。

1. Colab ランタイムのローカル SSD 上のモデル
2. Google ドライブ `マイドライブ/colab-llm-server/models/` 配下の `.gguf`（サブフォルダー・分割 GGUF・`mmproj` 自動認識）
3. `config/models.txt` / `config/models.local.txt` / `config/presets.local.ini` に登録したモデル

手元の API クライアント（Cline、Roo Code、Continue、Open WebUI など）や内蔵 WebUI からまだランタイムに無いモデルを選ぶと、その場で Google ドライブ（または URL）からランタイム SSD へ高速ダウンロードし、前のモデルを VRAM から自動解放して切り替えます。ランタイムのディスク空きが足りない場合は、古いローカルキャッシュを自動で整理します（Google ドライブのファイルは消しません）。

### 起動時にモデルを指定する

`config/config.local.env` の `MODEL`、または `./up.sh <モデル>` / `./restart.sh <モデル>` に次の形式で指定できます。

- **Google ドライブのファイル名:** `MODEL=Qwen3-32B-Q4_K_M.gguf`（拡張子 `.gguf` は省略可）
- **Hugging Face リポジトリ + 量子化名:** `MODEL=hf:unsloth/Qwen3-32B-GGUF:UD-Q4_K_XL`
- **Hugging Face ファイルページ URL:** `MODEL=https://huggingface.co/owner/repo/blob/main/model.gguf`

非公開・ゲート付きのモデルを使うときは、`config/config.local.env` に `HF_TOKEN=hf_...` を書きます。

### モデルごとに設定を変える・別リポジトリの mmproj を使う

特定のモデルだけコンテキスト長や KV キャッシュ量子化、`mmproj` を変えたいときは、`config/presets.local.ini` を作って書きます。
量子化リポジトリ側に `mmproj` が同梱されていない場合でも、公式リポジトリ（`hf:owner/repo`）や URL を指定して組み合わせられます。

```ini
[Qwen3-32B-Q4_K_M]
ctx-size = 32768
cache-type-k = q8_0
cache-type-v = q8_0
```

また、`config/models.local.txt` の行末に `mmproj=...` を直接書くことでも別リポジトリの `mmproj` を紐付けられます（一度ダウンロードされた公式 `mmproj` は複数のモデル間で共有されます）。

### モデルを追加でダウンロードする

`model-download.bat` を実行するか、次のようにコマンドで渡します。`--to-drive` を付けると Google ドライブにも保存して次回のランタイムで再利用します。

```bash
./model-download.sh hf:bartowski/Qwen_Qwen3-14B-GGUF:Q4_K_M --to-drive
```

## Drive API の準備（高速ダウンロード・任意）

Google ドライブ上の大きな GGUF を速くランタイムへ転送するため、自分の Google Cloud プロジェクトの OAuth クライアントを使った **Drive API 並列ダウンロード** に対応しています。準備しなくても動きますが、その場合はマウントしたドライブからのコピーになります。

1. [Google Cloud コンソール](https://console.cloud.google.com/) でプロジェクトを作り、**Google Drive API** を有効にします（請求先アカウントは不要です）。
2. 「OAuth 同意画面」を「外部」で作り、自分の Google アカウントをテストユーザーに加えます。
3. 「認証情報」で **デスクトップ アプリ** の「OAuth クライアント ID」を作ります。
4. クライアントの JSON をダウンロードし、`config/drive-oauth-client.json` という名前で置きます。

次に `start.bat`（または `drive-auth.bat`）を実行すると認可の URL が開き、許可すると並列ダウンロードが有効になります。

- Drive API の権限は読み取り専用（`drive.readonly`）に限られます。
- リフレッシュトークンは手元の `.state/drive-token.json` にのみ保存され、Colab VM には約 1 時間で切れるアクセストークンだけが送られます。
- `config.local.env` で `USE_DRIVE=api` にすると、毎回の `colab drivemount` を省略して Drive API だけでドライブの GGUF を一覧・高速取得できます。
- 認可を取り消すときは `./drive-auth.sh revoke`（または `drive-auth.bat revoke`）を実行します。

## 注意

- **SSH 接続の上限:** Colab のランタイムには同時に 1 本しか SSH をつなげません。このツールは 1 本の接続を共有して使うため、手で VM に入るときは `colab ssh` ではなく `ssh.bat`（`./ssh.sh`）を使ってください。
- **ビルドのキャッシュ:** 初回起動時は割り当てられた GPU 向けに `llama-server` をビルドするため 2〜3 分かかります。Google ドライブをマウントしていればビルド済みバイナリをキャッシュし、次回からは数秒で展開します。
- **表示の言語:** 日本語の環境なら日本語、それ以外では英語で表示します。`LLM_COLAB_LANG` を `ja` か `en` にすると固定できます。
- **WSL ディストリビューション:** 既定以外の WSL を使うときは、環境変数 `LLM_COLAB_WSL_DISTRO` に名前を設定してから `.bat` を実行します。
